"""HTTP-клиент к судам: дроссель, обязательный User-Agent, cp1251, журнал.

Ни одного запроса мимо этого клиента. Дроссель тут не «вежливая настройка»,
а условие, на котором проект вообще ходит на суды; счётчик запросов и лог —
чтобы этот факт можно было проверить, а не только пообещать.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime

import httpx

from .config import Settings
from .config import settings as default_settings
from .encoding import decode
from .urls import with_captcha

log = logging.getLogger("harvester.http")


class DailyCapReached(RuntimeError):
    """Дневной потолок запросов к суду исчерпан."""


class OutsideCollectionWindow(RuntimeError):
    """Массовый обход запущен вне ночного окна."""


class CaptchaNotPassed(RuntimeError):
    """Суд с капчей не пропустил нас после всех попыток."""

    def __init__(self, message: str, *, responses: tuple[Response, ...] = ()):
        super().__init__(message)
        self.responses = responses


class CourtOnCooldown(RuntimeError):
    """Суд просил отступить, и срок паузы ещё не вышел."""


class AlreadyHarvesting(RuntimeError):
    """На машине уже идёт обход. Второй сделал бы двойной темп."""


#: Открытый файл замка. Живёт до конца процесса намеренно: замок и должен
#: держаться всё это время, а `flock` ядро снимает само при выходе.
_HARVEST_LOCK: list = []


def platform_of(host: str) -> str:
    """Платформа, к которой относится сайт: у каждой свой антибрутфорс.

    Все суды на `sudrf.ru` — одна платформа ГАС «Правосудие», и считает
    она запросы вместе (20.08.2026: семь судов ответили 429 в одну минуту).
    Сайт ВС РФ — другая система со своей защитой; делить с ГАС бюджет
    запросов ему незачем, а отнимать темп у свода КСОЮ — тем более.
    """
    host = host.lower()
    if host == "sudrf.ru" or host.endswith(".sudrf.ru"):
        return "gas"
    if host == "vsrf.ru" or host.endswith(".vsrf.ru"):
        return "vsrf"
    if host == "ksrf.ru" or host.endswith(".ksrf.ru"):
        return "ksrf"
    if host == "kad.arbitr.ru":
        return "kad"
    return host


def claim_harvest_lock(
    settings: Settings | None = None, *, wait: bool = False, platform: str = "gas"
) -> None:
    """Занять замок на всю машину до конца процесса.

    `wait=True` — дождаться очереди вместо отказа. Нужно тем, кто обязан
    отработать, а не тем, кого запустили руками: суточный добег иначе
    не выполнится ни разу за шесть суток свода карточек, потому что свод
    держит замок почти непрерывно. Настоящее правило — «на суды ходит один
    процесс», а не «второй умирает»; 29.08.2026 добег умер в 05:00 именно
    от буквального прочтения.

    Общий дроссель считает время в переменной процесса (`_LAST_REQUEST_ANY`),
    и до сих пор этого хватало: обход был один. С расписанием их стало три —
    прогон очереди каждые полчаса, суточный добег и многодневный свод
    карточек, — и любые два, сойдясь во времени, выдержали бы каждый свои
    1,5 с, а ГАС увидел бы запрос каждые 0,75. Ровно на таком превышении
    20.08.2026 семь судов ответили 429 в одну минуту.

    Замок файловый и берётся через `flock`: ядро снимает его само, когда
    процесс умирает, поэтому «залипшего» замка после Ctrl+C или паники
    не остаётся — в отличие от файла-флага, который пришлось бы убирать
    руками ровно тогда, когда никто не помнит, что он есть.

    **Замок держится за inode, а не за имя.** 29.08.2026 файл замка лежал
    внутри рабочего каталога, его оттуда удалили — и свод остался держать
    блокировку на осиротевшем inode, невидимую для всех остальных: любой
    второй обход входил свободно. Отсюда две меры: файл живёт вне дерева
    кода, а после захвата inode сверяется с тем, что лежит на диске.
    """
    settings = settings or default_settings
    # Замок — по платформе: правило «на суды ходит один процесс» про
    # антибрутфорс конкретной системы. Обход ВС РФ и свод КСОЮ могут
    # идти одновременно, два обхода ГАС — нет.
    path = settings.lock_path
    if platform != "gas":
        path = path.with_name(f"{path.stem}-{platform}{path.suffix}")
    path.parent.mkdir(parents=True, exist_ok=True)

    while True:
        # "a", а не "w": усекать нечего, нам нужен только сам файл.
        handle = path.open("a")
        if wait:
            fcntl.flock(handle, fcntl.LOCK_EX)
        else:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                handle.close()
                raise AlreadyHarvesting(
                    f"обход уже идёт (замок {path}); второй процесс удвоил бы темп на ГАС"
                ) from exc

        try:
            same_file = path.stat().st_ino == os.fstat(handle.fileno()).st_ino
        except FileNotFoundError:
            same_file = False
        if same_file:
            break
        # Пока мы ждали, файл подменили. Наш замок теперь ничей — берём заново.
        handle.close()
    _HARVEST_LOCK.append(handle)


def cooldown_left(domain: str) -> float:
    """Сколько секунд ещё нельзя трогать этот суд."""
    return max(0.0, _COOLDOWNS.get(domain, 0.0) - time.monotonic())


#: Какой адрес выхода сейчас в работе. Перебор общий на процесс, как и всё
#: состояние по хостам: блокировка адреса — свойство машины, а не задачи.
_SOURCE_INDEX = 0


def active_source(addresses: tuple[str, ...]) -> str | None:
    """Адрес, с которого уходит текущий запрос. Пусто — основной адрес."""
    if not addresses:
        return None
    return addresses[_SOURCE_INDEX % len(addresses)]


def rotate_source(addresses: tuple[str, ...]) -> bool:
    """Перейти к следующему адресу выхода по кругу.

    `False` — переходить некуда: адрес один или их нет. Решение владельца
    18.10.2026 (`docs/ethics.md`): адреса чередуются на каждый запрос, а не
    держатся до отказа, — тогда на каждый адрес приходится втрое меньше
    запросов, а пауза между ними втрое больше; общий темп при этом не растёт.
    Когда заблокированы все — сбор останавливается.
    """
    global _SOURCE_INDEX
    if len(addresses) < 2:
        return False
    _SOURCE_INDEX = (_SOURCE_INDEX + 1) % len(addresses)
    return True


#: Как часто стучаться в суд на паузе, если проба задана. Три минуты —
#: это двадцать запросов в час против тысячи двухсот при обычном сборе,
#: то есть вежливый стук, а не давление.
PROBE_EVERY_SECONDS = 180.0


def wait_out_cooldown(
    domain: str,
    stop: threading.Event,
    probe: Callable[[], bool] | None = None,
) -> bool:
    """Дождаться конца паузы у суда. `False` — ждать больше нечего, уходим.

    `probe` — способ спросить суд, отвечает ли он снова. Нужен потому, что
    получасовая пауза ниоткуда не взялась: платформа отказывает вёрсткой
    с кодом 200 и никогда не говорит, сколько ждать. За сутки 07.09.2026 —
    190 отказов, ни одного `429`, ни одного `Retry-After`. Тридцать минут
    на отказ — это 95 судо-часов простоя в сутки на четыре суда, и если
    суды оживают раньше, платим мы их зря.

    Проба не продлевает паузу и не считается сбором: один запрос,
    `arm_back_off=False`. Ответил суд — пауза снимается и в журнал идёт
    настоящее время восстановления; не ответил — ждём дальше.

    Раньше поток на паузе просто заканчивался: ночной прогон всё равно
    умирал к утру, и следующий запуск начинал с чистого листа. При
    круглосуточной работе процесс живёт сутками, и такой уход означал бы,
    что суд, однажды попросивший отступить, больше не собирается никогда.
    20.08.2026 так и вышло: к семи утра из десяти судов работал один,
    а у девяти оставалось по шестьсот несобранных окон.

    Живёт здесь, а не в прогоне очереди, потому что пауза — свойство
    клиента: `_COOLDOWNS` рядом, и обоим потребителям (очередь, свод
    карточек) не нужно тянуть друг у друга приватные имена.
    """
    started = time.monotonic()
    planned = cooldown_left(domain)
    next_probe = started + PROBE_EVERY_SECONDS

    while not stop.is_set():
        left = cooldown_left(domain)
        if left <= 0:
            if planned > 0:
                log.info(
                    "%s: пауза выдержана целиком, %.0f мин",
                    domain,
                    (time.monotonic() - started) / 60,
                )
            return True

        if probe is not None and time.monotonic() >= next_probe:
            next_probe = time.monotonic() + PROBE_EVERY_SECONDS
            waited = (time.monotonic() - started) / 60
            try:
                answered = probe()
            except Exception as exc:  # noqa: BLE001 — проба не роняет ожидание
                log.warning("%s: проба не удалась: %s", domain, exc)
                answered = False
            if answered:
                log.info(
                    "%s: ответил через %.0f мин, планировалось ждать %.0f — пауза снята",
                    domain,
                    waited,
                    planned / 60,
                )
                _COOLDOWNS.pop(domain, None)
                return True
            log.info("%s: проба на %.0f мин — ещё держит", domain, waited)

        log.info("%s: пауза ещё %.0f мин, поток ждёт", domain, left / 60)
        # Спать до ближайшего из двух сроков: конца паузы и следующей пробы.
        # Иначе сон съедал паузу целиком, и проба не срабатывала ни разу —
        # именно так этот код и был написан сначала.
        delay = min(left, 60.0)
        if probe is not None:
            delay = min(delay, max(next_probe - time.monotonic(), 0.0))
        stop.wait(delay)
    return False


def _today() -> date:
    """Сегодняшняя дата по местному времени — по ней катится дневной потолок."""
    return datetime.now().date()


def within_night_window(window: tuple[int, int], moment: datetime | None = None) -> bool:
    """Попадает ли момент в окно сбора [от, до) по часам.

    Окно может пересекать полночь (23–5), поэтому сравнение не сплошное.
    """
    start, end = window
    hour = (moment or datetime.now()).hour
    if start <= end:
        return start <= hour < end
    return hour >= start or hour < end


@dataclass(slots=True)
class Response:
    url: str
    status_code: int
    content: bytes
    #: Заголовки ответа. Нужны из-за `Retry-After` у 429: сервер сам
    #: говорит, через сколько к нему можно, и гадать не надо.
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        # ГАС обычно отдаёт cp1251, ВС РФ — UTF-8, и заголовком ни тот ни другой
        # кодировку не объявляет. Решаем по платформе: 03.10.2026 выдача ВС,
        # прочитанная как cp1251, превратила номера в «РђРџР›26-18Р”», и ни одна
        # подпись поля не нашлась — у всех «дел» пропали УИД и даты.
        if platform_of(httpx.URL(self.url).host) in ("vsrf", "ksrf", "kad"):
            return self.content.decode("utf-8", errors="replace")
        # Страница отказа ГАС объявляет UTF-8 в HTML, а не в заголовке.
        if self.status_code == 403 and re.search(
            rb"<meta\b[^>]*\bcharset\s*=\s*[\"']?utf-8\b", self.content, re.IGNORECASE
        ):
            return self.content.decode("utf-8", errors="replace")
        return decode(self.content)


class CourtClient:
    """Синхронный клиент с дросселем на хост.

    Дроссель именно на хост, а не глобальный: обход нескольких судов
    параллельно не должен превращаться в очередь, но и разгонять один суд
    нельзя.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.Client | None = None,
        *,
        bulk: bool = False,
        captcha: object | None = None,
        captcha_form_url: object | None = None,
        client_factory: Callable[[str | None], httpx.Client] | None = None,
        keepalive_expiry: float | None = None,
    ):
        """`bulk=True` — режим массового обхода: он и только он обязан идти
        в ночное окно. Единичный диагностический запрос под это правило
        не подпадает, иначе проверить суд днём стало бы невозможно.

        `client_factory` — как собрать клиент под заданный адрес выхода.
        Нужен там, где у клиента свои заголовки и jar (КАД): при блокировке
        адреса клиент пересобирается, а не подменяется чужим.
        """
        self.settings = settings or default_settings
        self.bulk = bulk
        #: Решатель капчи и способ узнать, где у суда лежит форма с ней.
        #: Без них клиент на капча-судах просто вернёт страницу-заглушку,
        #: и это увидит `guards.classify` — молча ничего не потеряется.
        self.captcha = captcha
        self.captcha_form_url = captcha_form_url
        #: До какого момента суд трогать нельзя. Пауза общая на процесс:
        #: следующая задача не должна начинать с того, чем предыдущая
        #: только что заслужила отказ.
        self._cooldown_until: dict[str, float] = _COOLDOWNS
        # Состояние по хосту — общее на процесс, а не на экземпляр.
        # Клиент создаётся на каждое окно обхода, и если бы дроссель жил
        # в экземпляре, соседние окна одного суда стреляли бы подряд
        # без паузы: тысяча окон превратилась бы в тысячу таких стыков.
        self._last_request = _LAST_REQUEST
        self._requests_today = _REQUESTS_TODAY
        self._client_factory = client_factory
        self._keepalive_expiry = keepalive_expiry
        self._idle_clients: dict[str | None, httpx.Client] = {}
        #: Чужой клиент без способа его пересобрать — смены адреса не будет:
        #: подменить его нашим значило бы потерять и заголовки, и туннель
        #: (КС РФ ходит через обратный туннель с мака).
        self._rebuildable = client is None or client_factory is not None
        #: Адрес, под который собран текущий клиент: по нему видно, пора ли
        #: пересобирать клиент при переходе на следующий адрес круга.
        self._client_source: str | None = active_source(self.settings.source_addresses)
        self._client = client if client is not None else self._build_client()

    def _build_client(self) -> httpx.Client:
        """Собрать клиент под текущий адрес выхода.

        `local_address` и есть выбор адреса: сокет открывается с заданного
        адреса машины, а не с основного. Пусто — поведение прежнее.
        """
        source = active_source(self.settings.source_addresses)
        if self._client_factory is not None:
            return self._client_factory(source)
        limits = (
            {
                "limits": httpx.Limits(
                    max_connections=1,
                    max_keepalive_connections=1,
                    keepalive_expiry=self._keepalive_expiry,
                )
            }
            if self._keepalive_expiry is not None
            else {}
        )
        return httpx.Client(
            headers={
                "User-Agent": self.settings.user_agent,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "ru,en;q=0.8",
            },
            timeout=self.settings.request_timeout_seconds,
            follow_redirects=True,
            transport=httpx.HTTPTransport(local_address=source, **limits) if source else None,
            **limits,
        )

    def _rotate(self, *, keep_connection: bool = False) -> bool:
        """Сменить адрес круга. `False` — менять нечего: адрес один или их нет.

        Клиент под новый адрес собирается лениво, в `_sync_client`, — на
        первом запросе с этого адреса, а не в момент смены. Так круг
        продвигается и на успешном запросе, не собирая клиент впустую.
        """
        if not self._rebuildable:
            return False
        rotated = rotate_source(self.settings.source_addresses)
        if rotated and keep_connection and self._keepalive_expiry is not None:
            self._client.cookies.clear()
            self._idle_clients[self._client_source] = self._client
        return rotated

    def _sync_client(self) -> None:
        """Собрать клиент под текущий адрес круга, если тот сменился.

        При разрешённом повторном использовании берём клиент этого адреса
        из пула, иначе пересобираем. Чужой клиент без фабрики не подменяется.
        """
        if not self._rebuildable:
            return
        source = active_source(self.settings.source_addresses)
        if source == self._client_source:
            if self._idle_clients.get(source) is self._client:
                self._idle_clients.pop(source)
            return
        if self._idle_clients.get(self._client_source) is not self._client:
            with contextlib.suppress(Exception):
                self._client.close()
        self._client = self._idle_clients.pop(source, None) or self._build_client()
        self._client_source = source
        log.warning("адрес выхода: %s", source)

    def __enter__(self) -> CourtClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        try:
            self._client.close()
        finally:
            for client in self._idle_clients.values():
                if client is not self._client:
                    with contextlib.suppress(Exception):
                        client.close()
            self._idle_clients.clear()

    def _throttle(self, host: str) -> None:
        """Выдержать обе паузы: на этот суд и на платформу целиком.

        Вторая появилась 20.08.2026. Дроссель на хост казался достаточным,
        пока суды обходились по одному; десять параллельных потоков дают
        по запросу в каждый суд за те же три секунды, то есть больше трёх
        запросов в секунду на ГАС. Антибрутфорс считает их вместе и отвечает
        429 — сразу семи судам.
        """
        elapsed = time.monotonic() - self._last_request.get(host, 0.0)
        remaining = self.settings.min_delay_seconds - elapsed
        if remaining > 0:
            time.sleep(remaining)
        self._last_request[host] = time.monotonic()
        self._throttle_globally(platform_of(host))

    def _throttle_globally(self, platform: str = "gas") -> None:
        """Пауза между любыми двумя запросами, чей бы суд ни был.

        Замок общий на процесс: потоки судов ждут в нём по очереди,
        и суммарный темп получается ровно настроечный.
        """
        # setdefault атомарен: два потока, впервые пришедшие к платформе,
        # получат один и тот же замок, а не по своему.
        with _GLOBAL_GATE.setdefault(platform, threading.Lock()):
            elapsed = time.monotonic() - _LAST_REQUEST_ANY.get(platform, 0.0)
            remaining = self.settings.global_min_delay_seconds - elapsed
            if remaining > 0:
                time.sleep(remaining)
            _LAST_REQUEST_ANY[platform] = time.monotonic()

    def cooldown_left(self, host: str) -> float:
        """Сколько секунд ещё нельзя трогать этот суд."""
        return max(0.0, self._cooldown_until.get(host, 0.0) - time.monotonic())

    def back_off(self, host: str, seconds: float, reason: str) -> None:
        """Отступить от суда на заданный срок.

        Продолжать стучаться после отказа — это и есть накопление
        блокировки, от которого предупреждает §6 грамматики.
        """
        self._cooldown_until[host] = time.monotonic() + seconds
        log.warning("%s: пауза %.0f мин — %s", host, seconds / 60, reason)

    def _check_request(self, url: str, *, ignore_cooldown: bool = False) -> str:
        host = httpx.URL(url).host
        left = self.cooldown_left(host)
        if left > 0 and not ignore_cooldown:
            raise CourtOnCooldown(f"{host}: ещё {left / 60:.0f} мин паузы")
        if self.bulk and not within_night_window(self.settings.night_window):
            start, end = self.settings.night_window
            raise OutsideCollectionWindow(
                f"массовый обход разрешён только с {start}:00 до {end}:00"
            )
        if self._requests_today.get((host, _today()), 0) >= self.settings.daily_request_cap:
            raise DailyCapReached(
                f"{host}: исчерпан дневной потолок ({self.settings.daily_request_cap})"
            )

        return host

    def get_once(self, url: str) -> Response:
        """Одна проверка доступности без перехода к авторизации и повторов."""
        host = self._check_request(url)
        with host_lock(host):
            self._throttle(host)
            key = (host, _today())
            self._requests_today[key] = self._requests_today.get(key, 0) + 1
            response = self._client.get(url, follow_redirects=False)
            log.info("GET %s → %d (%d байт)", url, response.status_code, len(response.content))
            if response.status_code == 429:
                self.back_off(host, _cooldown_after_429(response, self.settings), "HTTP 429")
            elif _looks_throttled(response.content):
                self.back_off(host, self.settings.cooldown_seconds, "временная недоступность")
            return Response(
                url=url,
                status_code=response.status_code,
                content=response.content,
                headers=dict(response.headers),
            )

    def get(
        self, url: str, *, arm_back_off: bool = True, ignore_cooldown: bool = False
    ) -> Response:
        return self.request("GET", url, arm_back_off=arm_back_off, ignore_cooldown=ignore_cooldown)

    def post(self, url: str, *, json: object, arm_back_off: bool = True) -> Response:
        """POST с JSON — через тот же дроссель, паузу и потолок, что и GET.
        Нужен картотеке арбитражных судов: поиск там — POST (docs/kad.md)."""
        return self.request("POST", url, json=json, arm_back_off=arm_back_off)

    def request(
        self,
        method: str,
        url: str,
        *,
        json: object = None,
        arm_back_off: bool = True,
        ignore_cooldown: bool = False,
        return_503: bool = False,
    ) -> Response:
        """Запрос через дроссель.

        `ignore_cooldown=True` — постучаться в суд, который сейчас на паузе.
        Годится ровно для одного случая: узнать, отвечает ли он снова.
        Платформа никогда не говорит, сколько ждать (за сутки 07.09.2026 —
        ни одного `429` и ни одного `Retry-After`, все 190 отказов пришли
        вёрсткой с кодом 200), поэтому получасовая пауза — догадка, и цена
        догадки 95 судо-часов простоя в сутки. Ставить вместе
        с `arm_back_off=False`: проба не имеет права продлить паузу,
        которую проверяет.

        `arm_back_off=False` снимает автоматическое отступление по ответу
        «Информация временно недоступна». Нужно там, где этот ответ ещё
        не означает просьбы отойти: счётчик ко всей картотеке — самый
        дорогой запрос из возможных, и на большой картотеке сервер суда
        отвечает им же, просто не справившись. Отступать надо, когда
        не дался и облегчённый запрос, — иначе пауза встаёт раньше, чем
        мы успели проверить, в чём дело.
        """
        host = self._check_request(url, ignore_cooldown=ignore_cooldown)

        last_error: Exception | None = None
        #: Смены адреса выхода из-за отказа. Сами адреса и так чередуются
        #: (круг в `_sync_client`), а это — перебор внутри одного запроса,
        #: когда отказ пришёл адресу и с другого его можно сделать заново.
        #: Потолок — число адресов минус один: дальше перебирать нечего.
        rotations = 0
        max_rotations = max(0, len(self.settings.source_addresses) - 1)
        for attempt in range(1, self.settings.max_retries + max_rotations + 1):
            with host_lock(host):
                self._sync_client()
                self._throttle(host)
                key = (host, _today())
                self._requests_today[key] = self._requests_today.get(key, 0) + 1
                try:
                    response = self._client.request(method, url, json=json)
                except httpx.HTTPError as exc:
                    last_error = exc
                    log.warning(
                        "%s: попытка %d не удалась: %s: %s",
                        host,
                        attempt,
                        type(exc).__name__,
                        exc,
                    )
                    self._rotate()
                    continue

                log.info(
                    "%s %s → %d (%d байт)", method, url, response.status_code, len(response.content)
                )
                if response.status_code == 429:
                    # Тот же антибрутфорс, что и «Информация временно
                    # недоступна», только на уровне HTTP: nginx отдаёт
                    # 162 байта «429 Too Many Requests». По тексту его
                    # не опознать — придержание ищется по русской фразе
                    # в вёрстке, — и без этой ветки окно падало с `unknown`,
                    # а следующий запрос уходил через те же три секунды.
                    # Значит и пауза та же, что у страницы придержания.
                    # Но сперва пробуем другой адрес выхода: блокировка
                    # адресная, и с соседнего запрос может пройти.
                    if rotations < max_rotations and self._rotate():
                        rotations += 1
                        continue
                    self.back_off(host, _cooldown_after_429(response, self.settings), "HTTP 429")
                    raise CourtOnCooldown(f"{host}: HTTP 429, отступаем")
                if _blocked_page(response):
                    # «Доступ заблокирован» (КАД) — отказ адресу, а не суду:
                    # другой адрес выхода — прежде всего остального.
                    if rotations < max_rotations and self._rotate():
                        rotations += 1
                        continue
                    self._rotate()
                    return Response(
                        url=url, status_code=response.status_code, content=response.content
                    )
                throttled = (
                    _looks_throttled(response.content)
                    if arm_back_off or self._keepalive_expiry is not None
                    else False
                )
                if arm_back_off and throttled:
                    if rotations < max_rotations and self._rotate():
                        rotations += 1
                        continue
                    self.back_off(host, self.settings.cooldown_seconds, "суд придержал адрес")
                if response.status_code == 503 and return_503:
                    return Response(
                        url=url,
                        status_code=503,
                        content=response.content,
                        headers=dict(response.headers),
                    )
                if response.status_code >= 500:
                    last_error = httpx.HTTPStatusError(
                        f"{response.status_code}", request=response.request, response=response
                    )
                    self._rotate()
                    continue
                self._rotate(keep_connection=200 <= response.status_code < 300 and not throttled)
                return Response(url=url, status_code=response.status_code, content=response.content)

        if last_error is not None:
            self.back_off(host, self.settings.cooldown_seconds, "суд не отвечает")
        raise RuntimeError(f"{url}: не удалось получить ответ") from last_error

    def get_passing_captcha(
        self, url: str, attempts: int = 3, *, arm_back_off: bool = True
    ) -> Response:
        """Как `get`, но на капча-судах проходит капчу и повторяет запрос.

        Перебираются ПРОЧТЕНИЯ одной картинки, а не картинки: портал держит
        капчу на IP несколько минут и от неверных ответов не меняет —
        проверено, три захода за формой подряд дают тот же `captchaid`
        и те же байты. Значит новая форма ничего не даёт, а вот второй
        по вероятности вариант цифры — даёт.
        """
        from .captcha.gate import extract_challenge
        from .guards import Verdict, classify

        host = httpx.URL(url).host
        solver = self.captcha

        token = solver.cached(host) if solver is not None else None
        response = self.get(
            with_captcha(url, token.text, token.captchaid) if token else url,
            arm_back_off=arm_back_off,
        )
        verdict = classify(response.text).verdict
        # Уточнение диагноза для прежних UNKNOWN не меняет порядок запросов.
        # При ошибке портала или HTTP к форме повторно не обращаемся.
        if (
            response.status_code != 200
            or solver is None
            or self.captcha_form_url is None
            or verdict not in (Verdict.CAPTCHA_GATE, Verdict.UNKNOWN, Verdict.CAPTCHA_UNCONFIRMED)
        ):
            return response

        solver.forget(host)
        form = self.get(self.captcha_form_url(url))
        challenge = extract_challenge(form.text)
        if challenge is None:
            log.warning("%s: в форме нет капчи, исходный ответ %s", host, verdict.value)
            return response

        readings = solver.read(challenge, limit=attempts)
        refusals = []
        for text, _ in readings:
            candidate = with_captcha(url, text, challenge.captchaid)
            response = self.get(candidate, arm_back_off=arm_back_off)
            state = classify(response.text)
            if response.status_code != 200 or state.verdict is not Verdict.CAPTCHA_GATE:
                # Отсутствие повторного запроса кода не подтверждает выдачу.
                # Полноту проверяет harvest_listing после разбора всех страниц.
                if response.status_code == 200 and state.is_listing and state.total:
                    solver.accept(host, challenge, text)
                    log.info("%s: после капчи получена таблица, счётчик %d", host, state.total)
                else:
                    log.warning(
                        "%s: выдача после капчи не подтверждена, HTTP %d, %s",
                        host,
                        response.status_code,
                        state.verdict.value,
                    )
                return response
            # Не передаём в архив адрес с введённым кодом и идентификатором.
            refusals.append(Response(url, response.status_code, response.content))
            log.info("%s: вариант ответа отклонён", host)

        # Картинка не сменится ещё несколько минут, а значит и прочтения
        # будут те же. Отступаем, вместо того чтобы копить отказы.
        self.back_off(host, self.settings.captcha_cooldown_seconds, "капча не поддалась")
        raise CaptchaNotPassed(
            f"{host}: ни одно из {len(readings)} прочтений капчи не подошло",
            responses=tuple(refusals),
        )

    @property
    def requests_today(self) -> dict[str, int]:
        """Сколько запросов сделано к каждому суду СЕГОДНЯ."""
        today = _today()
        return {host: n for (host, day), n in self._requests_today.items() if day == today}


def _cooldown_after_429(response: Response, settings: Settings) -> float:
    """Сколько ждать после 429.

    По умолчанию столько же, сколько после страницы «Информация временно
    недоступна»: это один и тот же антибрутфорс, и делать вид, что HTTP-отказ
    легче, оснований нет. Если сервер прислал `Retry-After` и просит дольше —
    слушаем его; просит короче — всё равно ждём своё, отступать надо раньше,
    чем суд попросит второй раз.

    Форму `Retry-After` в виде даты не разбираем: суды присылают секунды,
    а ошибиться в разборе даты дороже, чем подождать положенное.
    """
    raw = response.headers.get("retry-after") or response.headers.get("Retry-After")
    try:
        asked = float(raw) if raw is not None else 0.0
    except ValueError:
        asked = 0.0
    return max(asked, settings.cooldown_seconds)


#: Всё состояние по хосту — общее на процесс: клиенты создаются на каждую
#: задачу, а суд один. Дроссель, счётчик и пауза обязаны его переживать.
_COOLDOWNS: dict[str, float] = {}

#: Момент последнего запроса к ГАС — к любому суду. Общий дроссель считает
#: от него, и замок у него свой: он бережёт не суд, а платформу.
#: По платформе: свой момент последнего запроса и свой замок очереди.
_LAST_REQUEST_ANY: dict[str, float] = {}
_GLOBAL_GATE: dict[str, threading.Lock] = {}
_LAST_REQUEST: dict[str, float] = {}
#: Запросы за сутки, по паре (суд, дата). Дата в ключе не для порядка:
#: пока обход запускался на ночь, процесс умирал каждое утро и счётчик
#: обнулялся заодно. Круглосуточный процесс живёт сутками, и без даты
#: потолок, взятый однажды, больше никогда бы не отпустил — все окна суда
#: посыпались бы в `DailyCapReached`, сжигая попытки.
_REQUESTS_TODAY: dict[tuple[str, date], int] = {}

#: По замку на суд. Обход идёт в несколько потоков — по одному на суд, —
#: но замок нужен и на случай, если два потока всё же сойдутся на одном
#: хосте: дроссель без него превращается в «оба подождали и оба выстрелили».
_HOST_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def host_lock(host: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _HOST_LOCKS.setdefault(host, threading.Lock())


_THROTTLE_MARKER = "Информация временно недоступна".encode("cp1251")

#: Страница отказа КАД. Приходит и кодом 451, и кодом 429 с тем же текстом,
#: и означает отказ адресу, а не суду.
_BLOCKED_PAGE = "Доступ заблокирован".encode()


def _blocked_page(response: httpx.Response) -> bool:
    """КАД отказал адресу: 451 или та же страница «Доступ заблокирован»."""
    return response.status_code == 451 or _BLOCKED_PAGE in response.content


def _looks_throttled(content: bytes) -> bool:
    """Дешёвая проверка до разбора: маркер ищется прямо в байтах cp1251."""
    return _THROTTLE_MARKER in content
