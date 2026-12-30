"""КАД: дела СИП и арбитражных судов округов, их итоговые акты (docs/kad.md).

Три этапа, как у ВС:

1. **поиск** — окна по дате регистрации дела, сверка со счётчиком.
   Выдача отдаёт не больше 40 страниц по 25 дел, поэтому окно, где дел
   больше тысячи, делится пополам. Дело попадает в выдачу суда, когда
   у него появилась инстанция этого суда, — даже давно зарегистрированное,
   поэтому закрытые окна перепроверяются по счётчику (`RECOUNT_DAYS`);
2. **документы** — карточка дела и список документов инстанций наших судов.
   Реквизиты храним у всех актов, `wanted` — у тех, чей текст нужен;
3. **тексты** — PDF только у `wanted`, только с `TEXTS_FROM`.

Доступ (решение владельца, `docs/ethics.md`): cookie проверки браузера
получает Chromium с маскировкой автоматизации; поиск, карточки и списки
документов — обычным `CourtClient` с этими cookie; PDF — тем же браузером,
потому что у каждого файла своя проверка, решаемая скриптом страницы.
Cookie `wasm` живёт около 10 минут — сессия обновляет их сама.
При отказе (429, 451, страница придержания) сессия отступает.

Маскировка (решение владельца 18.10.2026) по мотивам `cookie-fetcher`
проекта court-case-monitor (zeotq, CC BY-NC 4.0 — см. THIRD_PARTY_NOTICES.md):
флаги браузера, скрипт поверх страницы, подменяющий `navigator.webdriver`
и рвущий разведочный WebSocket, подавление трекеров и человеческая
последовательность «мышь → пауза → клик».
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import zip_longest

import httpx
from selectolax.parser import HTMLParser
from sqlalchemy import Engine, and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from .config import Settings
from .config import settings as default_settings
from .db.schema import kad_case, kad_doc, kad_doc_text, kad_window
from .db.store import save_raw_page
from .http import CourtOnCooldown, DailyCapReached, _cooldown_after_429, _today
from .raw import RawStore

log = logging.getLogger("harvester.kad")

BASE = "https://kad.arbitr.ru"
HOST = "kad.arbitr.ru"
#: Суд по интеллектуальным правам и десять арбитражных судов округов.
COURTS = (
    "SIP",
    "FASVVO",
    "FASVSO",
    "FASDVO",
    "FASZSO",
    "FASMO",
    "FASPO",
    "FASSZO",
    "FASSKO",
    "FASUO",
    "FASCO",
)
#: Окна поиска — с этой даты регистрации. 1992 — первые дела ФАС округов
#: (арбитражные суды округов созданы в 1992-м); СИП — с 2013-го.
#: Тексты качаются только с `TEXTS_FROM` (2025), так что глубокий сбор
#: даёт метаданные старых дел, но не их акты.
START = date(1992, 1, 1)
#: С какой даты публикации качать тексты.
TEXTS_FROM = date(2025, 1, 1)
#: Выдача отдаёт не больше 40 страниц по 25 дел (замер 18.10.2026).
SEARCH_CAP = 1000
#: Как часто перепроверять счётчик закрытого окна: дела старой регистрации
#: попадают в выдачу суда, когда доходят до него.
RECOUNT_DAYS = 7
# Последние месяцы чаще пополняются новыми инстанциями.
RECENT_RECOUNT_DAYS = 3
#: Как часто перечитывать документы дела, пока у нашей инстанции нет итога.
REFETCH_DAYS = 14
# После трёх карточек без ответа подряд отступаем, как при сбое выдачи ВС РФ.
_CARD_FAILURES = 3
#: Пауза между запросами к КАД. 18.10.2026 при трёх секундах и
#: полутора сотнях запросов за полчаса КАД ответил 429.
PAUSE_SECONDS = 6.0
COOKIE_TTL = 8 * 60
CHROMIUM = "/usr/bin/chromium"
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/155.0.0.0 Safari/537.36"
)
MAX_RUN_HOURS = 6.0

#: Трекеры: проверке не нужны, а свой след на сторонних доменах оставляют.
#: Список — как у court-case-monitor: mail.ru, аналитика Google и Яндекса,
#: vk.com, двойной клик.
BLOCKED = (
    "mail.ru",
    "yandex",
    "vk.com",
    "google-analytics",
    "googletagmanager",
    "doubleclick.net",
)

#: Поверх страницы: скрыть признак автоматизации и разведочный WebSocket.
#: `--disable-blink-features=AutomationControlled` снимает штатный признак,
#: но не мешает проверке прочитать его другими способами; defineProperty
#: перекрывает и их. WebSocket с адресом проверки («itsgonnafail») в
#: court-case-monitor подменён заглушкой «соединение закрыто» — проверка
#: считает отказ нормой и выдаёт cookie, настоящие сокеты идут как есть.
_STEALTH = """
(() => {
    Object.defineProperty(navigator, "webdriver", { get: () => false });

    const NativeWS = window.WebSocket;
    function FakeWS(url, protocols) {
        if (String(url).includes("itsgonnafail")) {
            this.readyState = 3;
            this.CONNECTING = 0;
            this.OPEN = 1;
            this.CLOSING = 2;
            this.CLOSED = 3;
            this.send = () => {};
            this.close = () => {};
            return;
        }
        return new NativeWS(url, protocols);
    }
    FakeWS.prototype = NativeWS.prototype;
    window.WebSocket = FakeWS;
})();
"""

#: Определения, чей текст нужен наравне с итоговыми актами.
USEFUL = ("прекращении производства", "судебных расходов", "обеспечительн")


def wanted(type_name: str | None, content: str | None, file_name: str | None) -> bool:
    """Качать ли текст акта. Итоговые — «Решения и постановления»;
    из определений — короткий список. Резолютивная часть — нет: полный
    текст придёт отдельным актом. Без файла — нечего качать."""
    if not file_name:
        return False
    content = (content or "").lower()
    if "резолютивная часть" in content:
        return False
    return type_name == "Решения и постановления" or any(word in content for word in USEFUL)


# --- разбор ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CaseRow:
    case_id: str
    number: str
    case_kind: str | None
    registration_date: date | None
    judge: str | None


_CARD = re.compile(r"/Card/([0-9a-f-]{36})")


def parse_search(html: str) -> tuple[list[CaseRow], int | None]:
    """Строки выдачи и счётчик «всего». Стороны не берём: ФИО с ИНН."""
    # SearchInstances отдаёт содержимое таблицы без обёртки <table>; браузер
    # вставляет его в готовый каркас. HTML-парсер такому фрагменту не доверяет
    # и выбрасывает <tr>/<td>, поэтому строки не находятся — достраиваем обёртку.
    if "<table" not in html:
        html = f"<table>{html}</table>"
    tree = HTMLParser(html)
    total = tree.css_first("#documentsTotalCount")
    rows = []
    for tr in tree.css("tr"):
        link = tr.css_first("a.num_case")
        if link is None:
            continue
        found = _CARD.search(link.attributes.get("href") or "")
        if not found:
            continue
        kind = tr.css_first("td.num div[title]")
        judge = tr.css_first("td.court div.judge")
        day = re.match(
            r"(\d{2})\.(\d{2})\.(\d{4})", (kind.attributes.get("title") or "") if kind else ""
        )
        rows.append(
            CaseRow(
                case_id=found.group(1),
                number=" ".join(link.text().split()),
                case_kind=((kind.attributes.get("class") or "").split() or [None])[0]
                if kind
                else None,
                registration_date=date(int(day[3]), int(day[2]), int(day[1])) if day else None,
                judge=(judge.attributes.get("title") or None) if judge else None,
            )
        )
    value = total.attributes.get("value") if total else None
    return rows, int(value) if value and value.isdigit() else None


def _ms_date(value: str | None) -> datetime | None:
    """`/Date(1791456237000)/` или ISO `2026-10-06T12:42:52` → момент."""
    if not value:
        return None
    # КАД отдаёт то миллисекунды в `/Date(...)/`, то ISO-строку —
    # 24.10.2026 формат сменился на второй. Разбираем оба.
    found = re.search(r"\d{10,}", value)
    if found:
        return datetime.fromtimestamp(int(found.group()) / 1000, tz=UTC)
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


# --- доступ ----------------------------------------------------------------


class Blocked(RuntimeError):
    """КАД не выдал cookie проверки или доступ к карточке заблокирован."""


class CardNotFound(RuntimeError):
    """Отдельная карточка недоступна, но это не доказывает отказ всего КАД."""


class CardServerError(RuntimeError):
    """Ошибка сервера при запросе отдельной карточки."""


class PdfTimeout(TimeoutError):
    """PDF не удалось получить за ограниченное число попыток."""


def _connection_reset(exc: BaseException) -> bool:
    """httpx и httpcore оборачивают системный сброс соединения."""
    import errno

    import httpcore

    pending = [exc]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno == errno.ECONNRESET:
            return True
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        # httpcore может передать исходную системную ошибку через args.
        if isinstance(current, (httpx.NetworkError, httpcore.NetworkError)):
            pending.extend(arg for arg in current.args if isinstance(arg, BaseException))
            if not current.__suppress_context__ and current.__context__ is not None:
                pending.append(current.__context__)
    return False


def _blocked(status: int, text: str) -> bool:
    return status == 451 or "Доступ заблокирован" in text


def _retry_after(response) -> float:
    from email.utils import parsedate_to_datetime

    raw = response.headers.get("retry-after") or response.headers.get("Retry-After")
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        try:
            return max(0.0, (parsedate_to_datetime(raw) - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0


def _refresh_refused(response) -> bool:
    return response.status in (401, 403, 429, 451) or (
        response.status >= 500 and _retry_after(response) > 30
    )


@dataclass(slots=True)
class _PdfAttempt:
    pdf: bytes | None = None
    timeout: bool = False
    pending: int = 0


class KadSession:
    """Браузер для cookie и PDF, `CourtClient` для остального."""

    def __init__(self, settings: Settings | None = None) -> None:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright

        from .http import CourtClient

        settings = (settings or default_settings).model_copy(
            update={"min_delay_seconds": PAUSE_SECONDS, "global_min_delay_seconds": PAUSE_SECONDS}
        )
        self._playwright_error = PlaywrightError
        self._playwright_timeout = PlaywrightTimeoutError
        #: Cookie проверки держим сами: при блокировке адреса клиент
        #: пересобирается под новый адрес выхода, а cookie это пережить
        #: обязаны — на них держится весь доступ к КАД.
        self._jar = httpx.Cookies()
        headers = {
            "User-Agent": UA,
            "Accept": "*/*",
            "Accept-Language": "ru-RU,ru;q=0.9",
            "X-Requested-With": "XMLHttpRequest",
            "X-Date-Format": "iso",
            "Origin": BASE,
            "Referer": BASE + "/",
        }

        def build(source: str | None) -> httpx.Client:
            client = httpx.Client(
                headers=headers,
                timeout=settings.request_timeout_seconds,
                follow_redirects=True,
                transport=httpx.HTTPTransport(local_address=source) if source else None,
            )
            for cookie in self._jar.jar:
                client.cookies.set(
                    cookie.name, cookie.value, domain=cookie.domain, path=cookie.path
                )
            return client

        # После сбоя запуска следующий этап создаст Playwright в том же процессе.
        with contextlib.ExitStack() as cleanup:
            self.client = CourtClient(settings, client_factory=build)
            cleanup.callback(self.client.close)
            self._pw = sync_playwright().start()
            cleanup.callback(self._pw.stop)
            self._launch()
            cleanup.callback(self._browser.close)
            self._refreshed = 0.0
            self.refresh()
            self._cleanup = cleanup.pop_all()

    def _launch(self) -> None:
        """Поднять браузер с маскировкой.

        Флаги и скрипты — по court-case-monitor (THIRD_PARTY_NOTICES.md):
        их набор проходит вторую проверку КАД, честный headless — нет
        (docs/kad.md). Версия User-Agent подобрана под установленный
        Chromium: расходящиеся версия агента и движка — сам по себе
        отпечаток, поэтому чужой Chrome/120 не берём.
        """
        self._browser = self._pw.chromium.launch(
            executable_path=CHROMIUM,
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                # Программный WebGL — решение владельца (docs/ethics.md):
                # без него проверка не проходит, рендеринг она не считает.
                "--enable-unsafe-swiftshader",
                "--enable-features=WebAssembly",
                "--enable-webgl",
                "--enable-accelerated-2d-canvas",
                "--font-render-hinting=none",
                "--no-first-run",
                "--hide-scrollbars",
                "--mute-audio",
                "--window-size=1366,768",
            ],
        )
        self._ctx = self._browser.new_context(
            user_agent=UA,
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            viewport={"width": 1366, "height": 768},
            extra_http_headers={"Wasm-Support": "true"},
        )
        self._ctx.add_init_script(_STEALTH)
        # Трекеры — первым слоем, PDF перехват вторым: последний перехват
        # в Playwright проверяется раньше, и вёрстка проверки доходит до
        # своих доменов через continue_, а наши PDF — через fetch.
        self._ctx.route("**/*", self._route)
        self._pdf_state = _PdfAttempt()
        self._ctx.route("**/Document/Pdf/**", self._capture_pdf)
        self._page = self._ctx.new_page()

    def _route(self, route) -> None:
        """Трекеры оборвать, остальное пропустить как есть."""
        url = route.request.url
        if any(domain in url for domain in BLOCKED):
            route.abort()
        else:
            route.continue_()

    def _capture_pdf(self, route) -> None:
        state = self._pdf_state
        state.pending += 1
        try:
            try:
                response = route.fetch()
            except self._playwright_timeout:
                state.timeout = True
                route.abort()
                return
            if response.status == 429:
                self.client.back_off(
                    HOST, _cooldown_after_429(response, self.client.settings), "HTTP 429"
                )
            elif response.status == 451:
                self.client.back_off(HOST, self.client.settings.cooldown_seconds, "HTTP 451")
            else:
                body = response.body()
                if body.startswith(b"%PDF"):
                    state.pdf = body
            route.fulfill(response=response)
        finally:
            state.pending -= 1

    def _count(self) -> None:
        """Шаг браузера — тоже запрос к КАД: та же пауза и тот же счётчик."""
        left = self.client.cooldown_left(HOST)
        if left > 0:
            raise CourtOnCooldown(f"{HOST}: ещё {left / 60:.0f} мин паузы")
        key = (HOST, _today())
        if self.client._requests_today.get(key, 0) >= self.client.settings.daily_request_cap:
            raise DailyCapReached(f"{HOST}: исчерпан дневной потолок")
        self.client._throttle(HOST)
        self.client._requests_today[key] = self.client._requests_today.get(key, 0) + 1

    def refresh(self) -> None:
        """Cookie проверки: главная, затем поиск — его кнопка запускает
        вторую проверку (`wasm`). Номер дела любой, результат не нужен.

        Перед заполнением формы — движение мыши и пауза на кадр отрисовки:
        проверка смотрит не только на cookie, но и на то, как страницей
        управляли; мгновенный клик сразу после загрузки — признак скрипта.
        """

        class RefreshFailure(Exception):
            pass

        refusals = []

        def observe(response):
            if response.url.startswith(BASE + "/") and (
                response.status in (429, 451)
                or (response.url == BASE + "/" and _refresh_refused(response))
            ):
                refusals.append(response)

        def check(response=None, *, inspect_page=True):
            self._check_refresh_denial(
                refusals[0] if refusals else response, inspect_page=inspect_page
            )

        def step(call, *, navigation=False):
            try:
                return call()
            except self._playwright_timeout as exc:
                check()
                raise RefreshFailure("тайм-аут") from exc
            except self._playwright_error as exc:
                # Chromium иногда прерывает goto до возврата объекта Response.
                # Сначала учитываем отказ, который мог прийти через событие.
                check()
                if not navigation or "net::ERR_HTTP_RESPONSE_CODE_FAILURE" not in str(exc):
                    raise
                raise RefreshFailure("ERR_HTTP_RESPONSE_CODE_FAILURE") from exc

        self._page.on("response", observe)
        try:
            for attempt in range(2):
                try:
                    self._count()
                    response = step(
                        lambda: self._page.goto(
                            BASE + "/", wait_until="domcontentloaded", timeout=60000
                        ),
                        navigation=True,
                    )
                    check(response)
                    if response is not None and response.status == 503:
                        raise RefreshFailure("HTTP 503")
                    self._refresh_form(step, check)
                    return
                except RefreshFailure as exc:
                    if attempt:
                        self.client.back_off(
                            HOST,
                            self.client.settings.cooldown_seconds,
                            f"сбой обновления cookie ({exc})",
                        )
                        raise CourtOnCooldown(
                            f"{HOST}: повторный сбой обновления cookie ({exc})"
                        ) from exc
                    log.warning("КАД: сбой обновления cookie (%s), повтор через 30 секунд", exc)
                    self._page.wait_for_timeout(30000)
                    check()
        finally:
            self._page.remove_listener("response", observe)

    def _check_refresh_denial(self, response, *, inspect_page: bool) -> None:
        if response is not None and _refresh_refused(response):
            self.client.back_off(
                HOST,
                max(self.client.settings.cooldown_seconds, _retry_after(response)),
                f"HTTP {response.status}",
            )
            raise CourtOnCooldown(f"{HOST}: HTTP {response.status}, отступаем")
        if not inspect_page:
            return
        text = ""
        with contextlib.suppress(Exception):
            text = self._page.content()
        if _blocked(0, text):
            self.client.back_off(HOST, self.client.settings.cooldown_seconds, "отказ КАД")
            raise CourtOnCooldown(f"{HOST}: отказ КАД, отступаем")

    def _refresh_form(self, step, check) -> None:
        self._page.wait_for_timeout(8000)
        # Окна уведомления может не быть.
        with contextlib.suppress(Exception):
            self._page.click(".js-promo_notification-popup-close", timeout=3000)
        self._page.mouse.move(240, 180, steps=12)
        self._page.evaluate(
            """async () => {
                await new Promise(requestAnimationFrame);
                await new Promise(resolve => setTimeout(resolve, 250));
            }"""
        )
        step(lambda: self._page.fill("#sug-cases textarea, #sug-cases input", "СИП-1/2026"))
        check()
        try:
            self._page.click("#b-form-submit button", delay=100)
        finally:
            check()
        # Ожидание с растущей задержкой: cookie приходят не мгновенно, а
        # постоянный интервал опрашивает страницу ровнее человека.
        delay = 500
        for _ in range(20):
            check(inspect_page=False)
            if any(c["name"] == "wasm" for c in self._ctx.cookies(BASE)):
                break
            self._page.wait_for_timeout(delay)
            delay = min(int(delay * 1.5), 3000)
        else:
            check()
            raise Blocked("КАД не выдал cookie проверки браузера")
        check()
        self._jar.clear()
        for c in self._ctx.cookies(BASE):
            self._jar.set(c["name"], c["value"], domain=c["domain"], path=c["path"])
        self._refreshed = time.monotonic()
        log.info("КАД: cookie обновлены")

    def _retry_503(self, call):
        """Повторить временную недоступность с ограниченной частотой."""
        for attempt in range(3):
            response = call()
            if response.status_code != 503 or _blocked(response.status_code, response.text):
                return response
            if self.client.cooldown_left(HOST) > 0:
                raise CourtOnCooldown(f"{HOST}: общая пауза после HTTP 503")
            requested = _retry_after(response)
            if attempt == 2 or requested > (30, 60)[attempt]:
                self.client.back_off(
                    HOST, max(requested, self.client.settings.cooldown_seconds), "HTTP 503"
                )
                raise CourtOnCooldown(f"{HOST}: HTTP 503, отступаем")
            delay = (30, 60)[attempt]
            log.warning("%s: HTTP 503, повтор через %d с", HOST, delay)
            time.sleep(delay)

    def _send(self, call):
        if time.monotonic() - self._refreshed > COOKIE_TTL:
            self.refresh()
        response = self._retry_503(call)
        if _blocked(response.status_code, response.text):
            self.client.back_off(HOST, self.client.settings.cooldown_seconds, "отказ КАД")
            raise CourtOnCooldown(f"{HOST}: отказ КАД, отступаем")
        return response

    def search(self, court: str, start: date, end: date, page: int = 1):
        payload = {
            "Page": page,
            "Count": 25,
            "Courts": [court],
            "DateFrom": f"{start:%Y-%m-%d}T00:00:00",
            "DateTo": f"{end:%Y-%m-%d}T23:59:59",
            "Sides": [],
            "Judges": [],
            "CaseNumbers": [],
            "WithVKSInstances": False,
        }
        return self._send(
            lambda: self.client.request(
                "POST", f"{BASE}/Kad/SearchInstances", json=payload, return_503=True
            )
        )

    def card(self, case_id: str):
        return self._send(
            lambda: self.client.request("GET", f"{BASE}/Card/{case_id}", return_503=True)
        )

    #: Соответствие заголовка инстанции её уровню в JSON карточки.
    _LEVEL_BY_TITLE = {
        "Первая инстанция": 1,
        "Апелляционная инстанция": 2,
        "Кассационная инстанция": 3,
        "Надзорная инстанция": 4,
        "По новым обстоятельствам": 5,
    }

    def card_instances(self, case_id: str) -> list[dict]:
        """Идентификаторы инстанций и их суды — из HTML карточки.

        JSON-эндпоинт `/Card/{id}` (XHR) теперь отдаёт `pravocaptcha`, поэтому
        берём идентификаторы из разметки: контейнер
        `b-chrono-item-header` с `data-court` и `data-id`, уровень — из
        заголовка `<strong>`. Документы по-прежнему берутся через
        `InstanceDocumentsPage` (он JSON отдаёт).
        """
        import re

        from .http import active_source

        def request_card():
            self._count()
            source = active_source(self.client.settings.source_addresses)
            headers = {
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.9",
                "Referer": BASE + "/",
                "Origin": BASE,
            }
            client = httpx.Client(
                headers=headers,
                cookies=self._jar,
                follow_redirects=True,
                timeout=self.client.settings.request_timeout_seconds,
                transport=httpx.HTTPTransport(local_address=source) if source else None,
            )
            try:
                response = client.get(f"{BASE}/Card/{case_id}")
            finally:
                client.close()
            if response.status_code != 503:
                self.client._rotate()
            if response.status_code == 429:
                self.client.back_off(
                    HOST, _cooldown_after_429(response, self.client.settings), "HTTP 429"
                )
                raise CourtOnCooldown(f"{HOST}: HTTP 429, отступаем")
            if _blocked(response.status_code, response.text):
                raise Blocked(f"{HOST}: доступ к карточке заблокирован")
            return response

        response = self._retry_503(request_card)
        if response.status_code != 200:
            message = f"{HOST}: карточка {response.status_code}"
            if response.status_code == 404:
                raise CardNotFound(message)
            if response.status_code == 500:
                delay = _retry_after(response)
                if delay:
                    self.client.back_off(
                        HOST,
                        max(delay, self.client.settings.cooldown_seconds),
                        "HTTP 500 Retry-After",
                    )
                    raise CourtOnCooldown(f"{HOST}: HTTP 500, отступаем")
                raise CardServerError(message)
            raise RuntimeError(message)
        html = response.text
        instances = []
        for m in re.finditer(
            r'<div class="b-chrono-item-header[^>]*data-court="([^"]*)"[^>]*data-id="([^"]*)"',
            html,
        ):
            court = m.group(1)
            iid = m.group(2)
            chunk = html[m.end() : m.end() + 400]
            sm = re.search(r"<strong>\s*(.*?)\s*</strong>", chunk, re.S)
            level_text = sm.group(1).strip() if sm else ""
            level = self._LEVEL_BY_TITLE.get(level_text, 1)
            instances.append({"Id": iid, "InstanceLevel": level, "Court": {"Tag": court}})
        return instances

    def docs(self, instance_id: str, case_id: str, page: int = 1):
        return self._send(
            lambda: self.client.request(
                "GET",
                f"{BASE}/Kad/InstanceDocumentsPage?id={instance_id}&caseId={case_id}"
                f"&withProtocols=true&perPage=30&page={page}",
                return_503=True,
            )
        )

    def pdf(self, case_id: str, doc_id: str, file_name: str) -> bytes | None:
        if time.monotonic() - self._refreshed > COOKIE_TTL:
            self.refresh()
        for attempt in range(3):
            self._count()
            state = _PdfAttempt()
            self._pdf_state = state
            try:
                self._page.goto(
                    f"{BASE}/Document/Pdf/{case_id}/{doc_id}/{file_name}?isAddStamp=True",
                    wait_until="domcontentloaded",
                    timeout=60000,
                )
            except self._playwright_timeout:
                state.timeout = True
            except Exception as exc:  # noqa: BLE001 — просмотрщик рвёт навигацию
                log.debug("%s: %s", doc_id, exc)
            # 15 секунд обычно; для начатого fetch — ещё до 35 секунд.
            for wait in range(100):
                if self.client.cooldown_left(HOST) > 0:
                    raise CourtOnCooldown(f"{HOST}: загрузка PDF приостановлена")
                if state.pdf is not None or (state.timeout and not state.pending):
                    break
                if wait >= 30 and not state.pending:
                    break
                try:
                    self._page.wait_for_timeout(500)
                except self._playwright_timeout:
                    state.timeout = True
            if state.pending:
                state.timeout = True
            if self.client.cooldown_left(HOST) > 0:
                raise CourtOnCooldown(f"{HOST}: загрузка PDF приостановлена")
            if state.pdf is not None or not state.timeout:
                return state.pdf
            log.warning("%s: тайм-аут PDF, попытка %d из 3", doc_id, attempt + 1)
            if attempt < 2:
                time.sleep(_TRANSIENT_BACKOFF[attempt])
        raise PdfTimeout(f"{doc_id}: тайм-аут PDF")

    def close(self) -> None:
        self._cleanup.close()


# --- поиск -----------------------------------------------------------------


def months(start: date, end: date) -> Iterator[tuple[date, date]]:
    current = date(start.year, start.month, 1)
    while current <= end:
        following = date(current.year + current.month // 12, current.month % 12 + 1, 1)
        yield max(current, start), min(following - timedelta(days=1), end)
        current = following


def _save_raw(engine: Engine, store: RawStore, url: str, content: bytes, kind: str) -> int:
    record = store.save(
        content,
        url=url,
        court_domain=HOST,
        http_status=200,
        content_kind=kind,
        extension="pdf" if kind == "kad_pdf" else "html",
    )
    with engine.begin() as connection:
        return save_raw_page(connection, record)


#: Паузы между повторами при сбое сети: КАД периодически отваливается на
#: несколько минут, и без них один такой сбой роняет весь шестичасовой прогон.
_TRANSIENT_BACKOFF = (30, 60, 120)


def _search_with_retry(session, court, start, end, page=1):
    """Поиск с повтором при сбое. `None` — не получилось, окно пропускаем."""
    for attempt in range(1, len(_TRANSIENT_BACKOFF) + 2):
        try:
            return session.search(court, start, end, page)
        except (CourtOnCooldown, DailyCapReached, Blocked):
            raise
        except Exception as exc:  # noqa: BLE001 — сбой сети не должен ронять прогон
            log.warning(
                "%s %s—%s стр. %d: попытка %d не удалась: %s",
                court,
                start,
                end,
                page,
                attempt,
                exc,
            )
            if attempt <= len(_TRANSIENT_BACKOFF):
                time.sleep(_TRANSIENT_BACKOFF[attempt - 1])
    return None


def _collect(
    session, engine, store, court, start, end, response=None
) -> tuple[dict[str, CaseRow], int | None]:
    rows: dict[str, CaseRow] = {}
    if response is None:
        response = _search_with_retry(session, court, start, end)
    if response is None:
        log.warning("%s %s—%s: выдача не получена, окно пропущено", court, start, end)
        return {}, None
    found, total = parse_search(response.text)
    _save_raw(engine, store, response.url, response.content, "kad_search")
    if total is None or total > SEARCH_CAP:
        return {}, total
    rows.update({r.case_id: r for r in found})
    for page in range(2, -(-total // 25) + 1):
        response = _search_with_retry(session, court, start, end, page)
        if response is None:
            log.warning("%s %s—%s стр. %d: пропущена", court, start, end, page)
            return rows, None
        _save_raw(engine, store, response.url, response.content, "kad_search")
        rows.update({r.case_id: r for r in parse_search(response.text)[0]})
    return rows, total


def _closed(
    session, engine, store, court, start, end, response=None
) -> tuple[dict[str, CaseRow], int, bool]:
    """Окно, сверенное со счётчиком. Больше тысячи дел или не сошлось — пополам."""
    rows, total = _collect(session, engine, store, court, start, end, response)
    if total is None:
        return rows, 0, False
    if total <= SEARCH_CAP and len(rows) == total:
        return rows, total, True
    if start >= end:
        return rows, total or len(rows), False
    middle = start + (end - start) // 2
    left, lt, lok = _closed(session, engine, store, court, start, middle)
    right, rt, rok = _closed(session, engine, store, court, middle + timedelta(days=1), end)
    return {**left, **right}, lt + rt, lok and rok


def _store_cases(engine: Engine, court: str, rows: list[CaseRow]) -> int:
    if not rows:
        return 0
    statement = insert(kad_case).values(
        [
            {
                "case_id": r.case_id,
                "number": r.number,
                "court_tag": court,
                "case_kind": r.case_kind,
                "registration_date": r.registration_date,
                "judge": r.judge,
            }
            for r in rows
        ]
    )
    with engine.begin() as connection:
        return len(
            connection.execute(
                statement.on_conflict_do_nothing(index_elements=["case_id"]).returning(
                    kad_case.c.case_id
                )
            ).all()
        )


def sweep_search(
    session,
    engine: Engine,
    store: RawStore,
    *,
    start: date = START,
    today: date | None = None,
    until: float | None = None,
) -> int:
    """Закрытое окно перепроверяется одним запросом счётчика."""
    today = today or date.today()
    now = datetime.now(UTC)
    stored = checked = 0
    with engine.connect() as connection:
        known_windows = {
            (row.court_tag, row.window_from): row for row in connection.execute(select(kad_window))
        }
    # Новые окна важнее сверок. В сверках чередуем последние 24 месяца
    # регистрации с архивом, чтобы обе очереди получали время этапа.
    month_index = today.year * 12 + today.month - 1 - 23
    recent_year, recent_month = divmod(month_index, 12)
    recent_from = date(recent_year, recent_month + 1, 1)
    priority, recent, archive = [], [], []
    for court in COURTS:
        for start_day, end_day in months(start, today):
            known = known_windows.get((court, start_day))
            if known is None or known.window_to != end_day:
                priority.append((-start_day.toordinal(), court, start_day, end_day, known))
            elif known.done_at <= now - timedelta(
                days=RECENT_RECOUNT_DAYS if start_day >= recent_from else RECOUNT_DAYS
            ):
                queue = recent if start_day >= recent_from else archive
                queue.append((known.done_at.timestamp(), court, start_day, end_day, known))
    windows = sorted(priority)
    for pair in zip_longest(sorted(recent), sorted(archive)):
        windows.extend(window for window in pair if window is not None)
    for _, court, start_day, end_day, known in windows:
        if until is not None and time.monotonic() > until:
            break
        response = None
        if known is not None and known.window_to == end_day:
            response = _search_with_retry(session, court, start_day, end_day)
            if response is None:
                continue
            _, total = parse_search(response.text)
            if total is None:
                _save_raw(engine, store, response.url, response.content, "kad_search")
                continue
            if total == known.total:
                _save_raw(engine, store, response.url, response.content, "kad_search")
                with engine.begin() as connection:
                    connection.execute(
                        update(kad_window)
                        .where(
                            kad_window.c.court_tag == court, kad_window.c.window_from == start_day
                        )
                        .values(done_at=func.now())
                    )
                checked += 1
                continue
        rows, total, ok = _closed(session, engine, store, court, start_day, end_day, response)
        new = _store_cases(engine, court, list(rows.values()))
        stored += new
        log.info(
            "%s %s—%s: %d дел из %s, новых %d%s",
            court,
            start_day,
            end_day,
            len(rows),
            total,
            new,
            "" if ok else " — окно не закрыто",
        )
        if ok:
            statement = insert(kad_window).values(
                court_tag=court, window_from=start_day, window_to=end_day, total=total
            )
            with engine.begin() as connection:
                connection.execute(
                    statement.on_conflict_do_update(
                        index_elements=["court_tag", "window_from"],
                        set_={"window_to": end_day, "total": total, "done_at": func.now()},
                    )
                )
    log.info("КАД: сверено неизменившихся окон %d, новых дел %d", checked, stored)
    return stored


# --- документы -------------------------------------------------------------


def _store_docs(engine: Engine, case_id: str, court: str, instance: dict, items: list[dict]) -> int:
    rows = []
    seen: set[str] = set()
    for d in items:
        if not d.get("IsAct") or d.get("IsDeleted"):
            continue
        #: Без идентификатора акт не сохраняется и не скачивается:
        #: пустой `doc_id` повторялся бы в одном INSERT и ронял прогон
        #: (ON CONFLICT DO UPDATE не умеет дважды трогать одну строку).
        doc_id = d.get("Id")
        if not doc_id:
            continue
        if doc_id in seen:
            continue
        seen.add(doc_id)
        content = "; ".join(d.get("ContentTypes") or []) or None
        rows.append(
            {
                "doc_id": doc_id,
                "case_id": case_id,
                "instance_id": instance["Id"],
                "court_tag": court,
                "instance_level": instance.get("InstanceLevel"),
                "type_name": d.get("DocumentTypeName"),
                "content": content,
                "finish_instance": bool(d.get("FinishInstance")),
                "decision": d.get("DecisionTypeName"),
                "publish_date": _ms_date(d.get("PublishDate")),
                "file_name": d.get("FileName") or None,
                "wanted": wanted(d.get("DocumentTypeName"), content, d.get("FileName")),
            }
        )
    if rows:
        statement = insert(kad_doc).values(rows)
        keep = (
            "type_name",
            "content",
            "finish_instance",
            "decision",
            "publish_date",
            "file_name",
            "wanted",
        )
        with engine.begin() as connection:
            connection.execute(
                statement.on_conflict_do_update(
                    index_elements=["doc_id"], set_={k: statement.excluded[k] for k in keep}
                )
            )
    return len(rows)


def fetch_docs(session, engine: Engine, *, until: float | None = None, chunk: int = 200) -> int:
    """Документы дел: впервые — у всех, затем раз в `REFETCH_DAYS`, пока
    у инстанции нашего суда нет акта, которым она закончилась."""
    import json

    stale = datetime.now(UTC) - timedelta(days=REFETCH_DAYS)
    finished = (
        select(kad_doc.c.case_id)
        .where(kad_doc.c.case_id == kad_case.c.case_id, kad_doc.c.finish_instance)
        .exists()
    )
    stored = cards = 0
    unavailable_cards: set[str] = set()
    consecutive_unavailable = 0
    while True:
        with engine.connect() as connection:
            pending = connection.execute(
                select(kad_case.c.case_id, kad_case.c.court_tag)
                .where(
                    or_(
                        kad_case.c.docs_fetched_at.is_(None),
                        and_(kad_case.c.docs_fetched_at < stale, ~finished),
                    ),
                    kad_case.c.case_id.not_in(unavailable_cards),
                )
                .order_by(
                    kad_case.c.docs_fetched_at.nulls_first(), kad_case.c.registration_date.desc()
                )
                .limit(chunk)
            ).all()
        if not pending:
            break
        for row in pending:
            if until is not None and time.monotonic() > until:
                log.info("КАД: обработано карточек %d, документов %d", cards, stored)
                return stored
            try:
                instances = session.card_instances(row.case_id)
            except (CourtOnCooldown, DailyCapReached, Blocked):
                raise
            except Exception as exc:  # noqa: BLE001
                if isinstance(
                    exc, (CardNotFound, CardServerError, httpx.TimeoutException)
                ) or _connection_reset(exc):
                    unavailable_cards.add(row.case_id)
                    consecutive_unavailable += 1
                    log.warning(
                        "%s: карточка недоступна (%s) — оставляем до следующего прогона",
                        row.case_id,
                        exc,
                    )
                    if consecutive_unavailable < _CARD_FAILURES:
                        continue
                    log.warning("%s: третья карточка подряд недоступна — отступаем", row.case_id)
                else:
                    log.warning("%s: карточка не получена (%s) — отступаем", row.case_id, exc)
                session.client.back_off(
                    HOST, session.client.settings.cooldown_seconds, "КАД не отдал карточку"
                )
                raise CourtOnCooldown(f"{HOST}: карточка недоступна, отступаем") from exc
            consecutive_unavailable = 0
            for instance in instances:
                court = (instance.get("Court") or {}).get("Tag")
                if court not in COURTS:
                    continue
                page = 1
                while True:
                    result = json.loads(session.docs(instance["Id"], row.case_id, page).content)[
                        "Result"
                    ]
                    stored += _store_docs(
                        engine, row.case_id, court, instance, result.get("Items") or []
                    )
                    if page >= (result.get("PagesCount") or 1):
                        break
                    page += 1
            with engine.begin() as connection:
                connection.execute(
                    update(kad_case)
                    .where(kad_case.c.case_id == row.case_id)
                    .values(docs_fetched_at=func.now())
                )

            cards += 1
    log.info("КАД: обработано карточек %d, документов %d", cards, stored)
    return stored


# --- тексты ----------------------------------------------------------------


def fetch_texts(session, engine: Engine, store: RawStore, *, until: float | None = None) -> int:
    """PDF нужных актов с `TEXTS_FROM`, от свежих к старым.

    Если текст не получен, акт остаётся в очереди до следующего прогона.
    """
    from .vsrf import pdf_text

    fetched = 0
    deferred: set[str] = set()
    timed_out = 0
    while True:
        with engine.connect() as connection:
            pending = connection.execute(
                select(kad_doc.c.doc_id, kad_doc.c.case_id, kad_doc.c.file_name)
                .where(
                    kad_doc.c.wanted,
                    kad_doc.c.text_fetched_at.is_(None),
                    kad_doc.c.doc_id.not_in(deferred),
                    kad_doc.c.publish_date
                    >= datetime.combine(TEXTS_FROM, datetime.min.time(), UTC),
                )
                .order_by(kad_doc.c.publish_date.desc())
                .limit(100)
            ).all()
        if not pending:
            return fetched
        for row in pending:
            if until is not None and time.monotonic() > until:
                return fetched
            try:
                body = session.pdf(row.case_id, row.doc_id, row.file_name)
            except PdfTimeout:
                timed_out += 1
                if timed_out >= 3:
                    session.client.back_off(
                        HOST, session.client.settings.cooldown_seconds, "тайм-ауты PDF"
                    )
                    raise CourtOnCooldown(f"{HOST}: повторные тайм-ауты PDF, отступаем") from None
                deferred.add(row.doc_id)
                continue
            timed_out = 0
            if body is None:
                log.warning("%s: PDF не отдан", row.doc_id)
                deferred.add(row.doc_id)
                continue
            url = f"{BASE}/Document/Pdf/{row.case_id}/{row.doc_id}/{row.file_name}"
            raw_id = _save_raw(engine, store, url, body, "kad_pdf")
            try:
                text = pdf_text(body, layout=True)
            except Exception as exc:  # noqa: BLE001 — один битый PDF не роняет сбор
                log.warning("%s: текст не вынут: %s", row.doc_id, exc)
                deferred.add(row.doc_id)
                continue
            if not text.strip():
                log.warning("%s: PDF не содержит текста", row.doc_id)
                deferred.add(row.doc_id)
                continue
            statement = insert(kad_doc_text).values(
                doc_id=row.doc_id, raw_page_id=raw_id, plain_text=text
            )
            with engine.begin() as connection:
                connection.execute(
                    statement.on_conflict_do_update(
                        index_elements=["doc_id"],
                        set_={
                            "plain_text": statement.excluded.plain_text,
                            "raw_page_id": statement.excluded.raw_page_id,
                        },
                    )
                )
                connection.execute(
                    update(kad_doc)
                    .where(kad_doc.c.doc_id == row.doc_id)
                    .values(text_fetched_at=func.now())
                )
            fetched += 1


def sweep(
    *, settings: Settings | None = None, only: str | None = None, max_hours: float = MAX_RUN_HOURS
) -> dict[str, int]:
    from sqlalchemy import create_engine

    settings = settings or default_settings
    store = RawStore(settings.raw_root)
    started = time.monotonic()
    seconds = max_hours * 3600
    until = started + seconds
    search_until = docs_until = until
    if only is None:
        # Очереди поиска и карточек могут занять весь прогон. Оставляем
        # время на PDF; остаток времени раннего этапа достаётся следующему.
        search_until = started + seconds / 3
        docs_until = started + seconds * 2 / 3
    result = {"search": 0, "docs": 0, "texts": 0}
    with contextlib.ExitStack() as cleanup:
        engine = create_engine(settings.database_url)
        cleanup.callback(engine.dispose)
        session = KadSession(settings)
        cleanup.callback(session.close)
        if only in (None, "search"):
            result["search"] = sweep_search(session, engine, store, until=search_until)
        if only in (None, "docs"):
            result["docs"] = fetch_docs(session, engine, until=docs_until)
        if only in (None, "texts"):
            result["texts"] = fetch_texts(session, engine, store, until=until)
    return result
