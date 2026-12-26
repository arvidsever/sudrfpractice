"""CLI каркаса: показать справочники, собрать URL, наполнить базу.

Живых запросов к судам здесь нет — на этом этапе проекта их нет нигде.
"""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path

from .directories import cartoteka, cartoteki, court, courts
from .urls import DateAxis, listing_url, page_count

#: Команды, которые ходят на суды. Каждая берёт замок на машину: общий
#: дроссель считает время в переменной процесса, поэтому два обхода разом
#: дали бы двойной темп — и 429, как 20.08.2026. Диагностика (`harvest
#: --pilot`) в списке намеренно: блокировку 19.08 принесли именно разовые
#: проверки мимо дросселя.
NETWORK_COMMANDS = frozenset({"harvest", "measure", "run", "catchup", "cards"})

#: Кто не отказывается, а ждёт очереди. Добег обязан отработать: свод
#: карточек держит замок почти непрерывно шесть суток, и «занято — выходим»
#: означало бы, что свежая практика не попадёт в индекс ни разу. Остальным
#: ждать нечего: свод поднимет таймер через полчаса, а разовую команду
#: запустил человек и он же решит, когда повторить.
WAIT_FOR_LOCK = frozenset({"catchup"})


def _parse_date(value: str):
    return datetime.strptime(value, "%d.%m.%Y").date()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harvester")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("courts", help="показать справочник кассационных судов")
    sub.add_parser("cartoteki", help="показать справочник картотек")
    sub.add_parser("load-directories", help="записать справочники в базу")

    url = sub.add_parser("url", help="собрать URL перечня и напечатать его")
    url.add_argument("--court", required=True, help="домен суда, напр. 2kas.sudrf.ru")
    url.add_argument("--cartoteka", required=True, help="ключ картотеки: g3 | u3 | p3 | adm3")
    url.add_argument(
        "--axis",
        default="publication",
        choices=[axis.value for axis in DateAxis],
        help="ось дат: entry | result | publication",
    )
    url.add_argument("--from", dest="date_from", required=True, help="дд.мм.гггг")
    url.add_argument("--to", dest="date_to", required=True, help="дд.мм.гггг")
    url.add_argument("--page", type=int, default=1)

    run = sub.add_parser("harvest", help="обойти окно и записать дела в базу")
    run.add_argument("--court", required=True)
    run.add_argument("--cartoteka", required=True)
    run.add_argument("--axis", default="publication", choices=[axis.value for axis in DateAxis])
    run.add_argument("--from", dest="date_from", required=True, help="дд.мм.гггг")
    run.add_argument("--to", dest="date_to", required=True, help="дд.мм.гггг")
    run.add_argument(
        "--pilot",
        type=int,
        metavar="N",
        help="наблюдаемый пилот: не больше N страниц и без требования ночного окна. "
        "Массовый обход идёт без этого флага и только ночью.",
    )

    measure = sub.add_parser("measure", help="замерить объём картотек (счётчик без дат)")
    measure.add_argument("--court", action="append", help="ограничить суды, можно повторять")
    measure.add_argument("--cartoteka", action="append", help="ограничить картотеки")
    measure.add_argument("--again", action="store_true", help="перемерить уже измеренные пары")
    measure.add_argument("--pilot", action="store_true", help="без требования ночного окна")

    plan_cmd = sub.add_parser("plan", help="нарезать глубину на окна и наполнить очередь")
    plan_cmd.add_argument("--from", dest="start", help="дд.мм.гггг, по умолчанию 01.10.2019")
    plan_cmd.add_argument("--to", dest="end", help="дд.мм.гггг, по умолчанию сегодня")
    plan_cmd.add_argument("--court", action="append")
    plan_cmd.add_argument("--cartoteka", action="append")
    plan_cmd.add_argument(
        "--axis",
        default="publication",
        choices=[axis.value for axis in DateAxis],
        help="ось дат: publication — дела с опубликованным актом; "
        "entry — все дела, включая нерассмотренные",
    )

    sub.add_parser("queue", help="показать состояние очереди")
    sub.add_parser("status", help="состояние сбора: темп, остаток, отказы")

    find = sub.add_parser("search", help="искать по собранному индексу")
    find.add_argument("--court", action="append", help="домен суда, можно повторять")
    find.add_argument("--cartoteka", action="append", help="ключ картотеки")
    find.add_argument("--judge", action="append", help="судья, точное имя из выдачи")
    find.add_argument("--result", action="append", help="результат, точная формулировка")
    find.add_argument("--lower-court", action="append", help="суд первой инстанции")
    find.add_argument("--number", help="часть номера дела")
    find.add_argument(
        "--text",
        help='слова в тексте акта: "фраза целиком", -исключение, or — альтернатива',
    )
    find.add_argument(
        "--norm",
        action="append",
        help='норма, на которую ссылается акт: "ст. 333 ГК", "12.8 КоАП"; можно повторять',
    )
    find.add_argument(
        "--sort",
        choices=["relevance", "date"],
        default="relevance",
        help="relevance — по плотности совпадения слов (по умолчанию), date — от свежих",
    )
    find.add_argument("--from", dest="decided_from", help="дата решения от, дд.мм.гггг")
    find.add_argument("--to", dest="decided_to", help="дата решения до, дд.мм.гггг")
    find.add_argument("--with-act", action="store_true", help="только с опубликованным актом")
    find.add_argument("--facets", action="store_true", help="показать счётчики по фасетам")
    find.add_argument("--limit", type=int, default=25)
    find.add_argument("--offset", type=int, default=0)

    supreme = sub.add_parser("vsrf", help="ВС РФ: выдача актов и «дел», затем тексты PDF")
    supreme.add_argument(
        "--only",
        choices=["acts", "claims", "listings", "texts", "reparse"],
        help="один этап; listings — обе выдачи без текстов;"
        " reparse — переразобрать выдачи из сырья, без сети",
    )
    supreme.add_argument("--from", dest="start", help="дд.мм.гггг, по умолчанию 01.01.2005")
    supreme.add_argument("--max-hours", type=float, default=6.0)

    constitutional = sub.add_parser("ksrf", help="КС РФ: список решений, затем тексты PDF")
    constitutional.add_argument(
        "--only",
        choices=["list", "texts", "retext"],
        help="один этап; retext — переизвлечь тексты из PDF в сырье, без сети",
    )
    constitutional.add_argument("--max-hours", type=float, default=6.0)

    arbitr = sub.add_parser("kad", help="КАД: поиск дел СИП и судов округов, акты, тексты")
    arbitr.add_argument("--only", choices=["search", "docs", "texts"], help="один этап")
    arbitr.add_argument("--max-hours", type=float, default=6.0)

    warn = sub.add_parser("alert", help="учесть исход задания и написать, если упало дважды")
    warn.add_argument("unit", nargs="?", help="имя задания systemd; исход — из SERVICE_RESULT")
    warn.add_argument("--test", action="store_true", help="отправить пробное письмо")

    text_of = sub.add_parser("act", help="напечатать текст акта по номеру дела")
    text_of.add_argument("number", help="номер дела, целиком или частью")
    text_of.add_argument("--limit", type=int, default=1, help="сколько актов показать")

    norms_cmd = sub.add_parser("norms", help="вынуть ссылки на нормы из текстов актов")
    norms_cmd.add_argument("--limit", type=int, help="не больше стольких текстов на источник")

    juid_cmd = sub.add_parser("juid", help="дозаполнить судебный УИД из сырья карточек")
    juid_cmd.add_argument("--limit", type=int, help="не больше стольких карточек")

    catch = sub.add_parser("catchup", help="добрать опубликованное за последние дни")
    catch.add_argument("--days", type=int, default=3, help="сколько дней назад, по умолчанию 3")
    catch.add_argument("--court", action="append")
    catch.add_argument(
        "--resume", action="store_true", help="учитывать последние полные окна публикации"
    )
    catch.add_argument("--repair-since", type=_parse_date, help="проверить пропуски с дд.мм.гггг")
    catch.add_argument("--pilot", action="store_true", help="без требования ночного окна")

    embed_cmd = sub.add_parser("embed", help="нарезать акты и посчитать эмбеддинги")
    embed_cmd.add_argument("--limit", type=int, help="сколько кусков посчитать за раз")

    dump_cmd = sub.add_parser("dump", help="снять дамп базы и положить в хранилище")
    dump_cmd.add_argument("--keep", type=int, default=7, help="сколько дампов держать")
    dump_cmd.add_argument("--force", action="store_true", help="снять, даже если за сегодня есть")

    archive = sub.add_parser("archive", help="выгрузить сырьё и веса в объектное хранилище")
    archive.add_argument("--dry-run", action="store_true", help="показать, но не заливать")
    archive.add_argument("--model", action="store_true", help="залить и веса решателя капчи")
    archive.add_argument(
        "--restore",
        action="store_true",
        help="наоборот: забрать сырьё из архива на диск (проверка, что копия разворачивается)",
    )
    archive.add_argument("--limit", type=int, help="при --restore: взять не больше N файлов")
    archive.add_argument(
        "--prune",
        action="store_true",
        help="освободить диск: удалить локальные страницы, подтверждённые в бакете",
    )
    archive.add_argument(
        "--keep-free",
        type=float,
        default=0.5,
        metavar="ДОЛЯ",
        help="при --prune: сколько диска держать свободным (по умолчанию 0.5)",
    )

    runner = sub.add_parser("run", help="прогнать очередь: собрать перечни по окнам")
    runner.add_argument("--court", action="append", help="ограничить суды, можно повторять")
    runner.add_argument("--limit", type=int, metavar="N", help="не больше N окон на суд")
    runner.add_argument("--max-hours", type=float, default=6.0, help="предел прогона, часов")
    runner.add_argument(
        "--pilot", action="store_true", help="наблюдаемый прогон: без требования ночного окна"
    )

    acts = sub.add_parser("cards", help="обойти карточки дел: тексты актов, участники, движение")
    acts.add_argument("--court", help="домен суда, напр. 5kas.sudrf.ru")
    acts.add_argument("--all", action="store_true", help="все суды кругами, вместо одного")
    acts.add_argument("--cartoteka", help="ограничить картотекой: g3 | u3 | p3 | adm3")
    acts.add_argument("--limit", type=int, help="взять не больше N карточек за прогон")
    acts.add_argument(
        "--with-act",
        action="store_true",
        help="только дела со ссылкой на акт: 1,6 млн вместо 2,7 — вдвое короче срок",
    )
    acts.add_argument(
        "--since",
        help="только дела с датой решения не раньше этой, дд.мм.гггг",
    )
    acts.add_argument(
        "--pilot",
        action="store_true",
        help="наблюдаемый прогон: без требования ночного окна",
    )

    args = parser.parse_args(argv)

    if args.command in NETWORK_COMMANDS:
        from .http import AlreadyHarvesting, claim_harvest_lock

        try:
            claim_harvest_lock()
        except AlreadyHarvesting as exc:
            if args.command not in WAIT_FOR_LOCK:
                print(exc)
                # EX_TEMPFAIL: «не сейчас», а не «сломалось». Задание свода
                # считает этот код успехом (SuccessExitStatus=75): 30.09.2026
                # добег взял замок после свода, два следующих запуска свода
                # вышли с единицей, и тревога написала о поломке, которой
                # не было. Для ручного вызова код по-прежнему ненулевой.
                return 75
            # Печатью, а не журналом: логи настраиваются ниже, каждой
            # командой отдельно, и до них сообщение бы не дожило. А знать
            # надо сразу — снаружи «ждёт очереди» и «повис» неотличимы.
            print(f"{exc}; жду очереди", flush=True)
            claim_harvest_lock(wait=True)

    if args.command == "courts":
        for item in courts():
            mark = "капча" if item.has_captcha else "—"
            number = item.number if item.number is not None else "—"
            print(f"{number:>2}  {item.domain:<16} {mark:<6} {item.title}")
        return 0

    if args.command == "cartoteki":
        for item in cartoteki():
            print(
                f"{item.id:<5} delo_id={item.delo_id:<8} new={item.new:<8} "
                f"{item.delo_table:<11} {item.doc_prefix:<16} {item.title}"
            )
        return 0

    if args.command == "load-directories":
        from .db.load_directories import load

        loaded_courts, loaded_cartoteki = load()
        print(f"судов: {loaded_courts}, картотек: {loaded_cartoteki}")
        return 0

    if args.command == "harvest":
        import logging

        from .harvest import harvest_listing

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        result = harvest_listing(
            court(args.court),
            cartoteka(args.cartoteka),
            DateAxis(args.axis),
            _parse_date(args.date_from),
            _parse_date(args.date_to),
            bulk=args.pilot is None,
            max_pages=args.pilot,
        )
        print(
            f"обход {result.run_id}: {result.status}, счётчик {result.expected}, "
            f"дел {result.cases}, ссылок на акты {result.acts}, страниц {result.pages}"
        )
        if result.note:
            print(result.note)
        return 0 if result.status in ("complete", "pilot") else 1

    if args.command == "measure":
        import logging

        from .volume import measure_all

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        results = measure_all(
            only_courts=args.court,
            only_cartoteki=args.cartoteka,
            bulk=not args.pilot,
            skip_measured=not args.again,
        )
        measured = [r for r in results if r.status == "measured"]
        total = sum(r.total_cases or 0 for r in measured)
        print(f"замерено пар: {len(measured)} из {len(results)}, дел суммарно: {total}")
        for r in results:
            if r.status != "measured":
                print(f"  {r.court_domain}/{r.cartoteka_id}: {r.status} — {r.note or ''}")
        return 0

    if args.command == "plan":
        from .plan import CORPUS_START, fill_queue

        added, existed = fill_queue(
            axis=DateAxis(args.axis),
            start=_parse_date(args.start) if args.start else CORPUS_START,
            end=_parse_date(args.end) if args.end else None,
            only_courts=args.court,
            only_cartoteki=args.cartoteka,
        )
        print(f"заданий добавлено: {added}, уже было: {existed}")
        return 0

    if args.command == "embed":
        import logging

        from sqlalchemy import create_engine

        from .config import settings
        from .embeddings import fill_embeddings, split_pending

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        engine = create_engine(settings.database_url)
        print(f"нарезано кусков: {split_pending(engine)}")
        print(f"посчитано эмбеддингов: {fill_embeddings(engine, limit=args.limit)}")
        return 0

    if args.command == "dump":
        import logging

        from .dump import make_dump
        from .s3 import S3Store

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        key = make_dump(S3Store(), keep=args.keep, force=args.force)
        print(f"дамп выгружен: {key}" if key else "дамп за сегодня уже есть")
        return 0

    if args.command == "vsrf":
        import logging

        from .http import AlreadyHarvesting, claim_harvest_lock
        from .vsrf import START, sweep

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        logging.getLogger("httpx").setLevel(logging.WARNING)
        if args.only == "reparse":
            # Без сети и без замка платформы: читает только сырьё и базу.
            from sqlalchemy import create_engine

            from .config import settings
            from .s3 import S3Store
            from .vsrf import reparse

            result = reparse(create_engine(settings.database_url), settings.raw_root, S3Store())
            print(f"страниц переразобрано {result['pages']}, не прочитано {result['unread']}")
            return 0
        try:
            # Свой замок платформы: ВС не делит бюджет с ГАС и не ждёт свод КСОЮ.
            # Тексты — под отдельным замком и идут вторым потоком рядом
            # с выдачами: у каждого процесса своя пауза и свой дневной
            # потолок, так что сайт ВС видит вдвое больший темп. Решение
            # владельца от 04.10.2026 (docs/vsrf.md); придержит — вернуть
            # один поток, убрав `sudrf-vsrf-texts.timer`.
            claim_harvest_lock(platform="vsrf-texts" if args.only == "texts" else "vsrf")
        except AlreadyHarvesting as exc:
            print(exc)
            return 75
        result = sweep(
            only=args.only,
            start=_parse_date(args.start) if args.start else START,
            max_hours=args.max_hours,
        )
        print(f"актов {result['acts']}, «дел» {result['claims']}, текстов {result['texts']}")
        return 0

    if args.command == "kad":
        import logging

        from .http import AlreadyHarvesting, CourtOnCooldown, DailyCapReached, claim_harvest_lock
        from .kad import Blocked, sweep

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        logging.getLogger("httpx").setLevel(logging.WARNING)
        try:
            claim_harvest_lock(platform="kad")
        except AlreadyHarvesting as exc:
            print(exc)
            return 75
        try:
            result = sweep(only=args.only, max_hours=args.max_hours)
        except (CourtOnCooldown, DailyCapReached) as exc:
            print(f"КАД: сбор приостановлен: {exc}")
            return 75
        except Blocked as exc:
            # Отказ и со свежими cookie — не «не сейчас», а повод разобраться:
            # падаем, и после второго раза придёт письмо.
            print(exc)
            return 1
        except RuntimeError as exc:
            print(f"КАД: сбой соединения, прогон остановлен: {exc}")
            return 1
        print(f"новых дел {result['search']}, актов {result['docs']}, текстов {result['texts']}")
        return 0

    if args.command == "ksrf":
        import logging

        from .http import AlreadyHarvesting, claim_harvest_lock
        from .ksrf import Unreachable, sweep

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        logging.getLogger("httpx").setLevel(logging.WARNING)
        if args.only == "retext":
            # Без сети и без замка платформы: читает только сырьё и базу.
            from sqlalchemy import create_engine

            from .config import settings
            from .ksrf import retext
            from .s3 import S3Store

            result = retext(create_engine(settings.database_url), settings.raw_root, S3Store())
            print(f"текстов переизвлечено {result['done']}, не прочитано {result['unread']}")
            return 0
        try:
            claim_harvest_lock(platform="ksrf")
        except AlreadyHarvesting as exc:
            print(exc)
            return 75
        try:
            result = sweep(only=args.only, max_hours=args.max_hours)
        except Unreachable as exc:
            # Сайт КС пускает только через туннель с мака владельца. Нет туннеля —
            # «не сейчас», а не поломка: тревога о нём будить не должна.
            print(f"КС недоступен (туннель с мака не поднят?): {exc}")
            return 75
        print(f"новых решений {result['list']}, текстов {result['texts']}")
        return 0

    if args.command == "alert":
        import logging
        import os

        from .alert import handle, smtp_sender

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        send = smtp_sender()
        if args.test:
            send("пробное письмо", "Если это письмо дошло, тревоги сервера дойдут тоже.")
            print("пробное письмо отправлено")
            return 0
        state = Path(os.environ.get("STATE_DIRECTORY", "."))
        result = os.environ.get("SERVICE_RESULT", "unknown")
        try:
            subject = handle(args.unit, result, state, send)
        except Exception as exc:  # noqa: BLE001 — тревога не роняет задание
            print(f"письмо не ушло: {exc}")
            return 0
        print(f"{args.unit}: {result}" + (f", письмо: {subject}" if subject else ""))
        return 0

    if args.command == "norms":
        import logging

        from sqlalchemy import create_engine

        from .config import settings
        from .norms import backfill

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        result = backfill(create_engine(settings.database_url), limit=args.limit)
        print(
            f"разобрано текстов: кассация и апелляция {result['act']},"
            f" ВС {result['vsrf']}, КС {result['ksrf']}"
        )
        return 0

    if args.command == "juid":
        import logging

        from sqlalchemy import create_engine

        from .config import settings
        from .juid import backfill
        from .s3 import S3Store

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        result = backfill(
            create_engine(settings.database_url), settings.raw_root, S3Store(), limit=args.limit
        )
        print(
            f"УИД найден у {result['found']}, в карточке нет у {result['absent']},"
            f" сырьё не прочитано у {result['unread']}"
        )
        return 0

    if args.command == "act":
        from sqlalchemy import create_engine, select

        from .config import settings
        from .db.schema import act, act_text, case

        engine = create_engine(settings.database_url)
        with engine.connect() as connection:
            rows = connection.execute(
                select(
                    case.c.case_number,
                    case.c.court_domain,
                    case.c.decision_date,
                    case.c.judge,
                    case.c.result,
                    case.c.card_url,
                    case.c.judicial_uid,
                    act_text.c.plain_text,
                    act_text.c.text_sha256,
                )
                .select_from(
                    case.join(act, act.c.case_pk == case.c.id).join(
                        act_text, act_text.c.act_id == act.c.id
                    )
                )
                .where(case.c.case_number.ilike(f"%{args.number}%"))
                .order_by(case.c.decision_date.desc().nulls_last(), act.c.text_number)
                .limit(args.limit)
            ).all()

        from .search import higher_texts, instances, uid_of_supreme_act

        def print_instances(uid: str | None) -> None:
            # Одно дело в разных инстанциях: что с ним стало выше и ниже.
            # Одна строка — это само открытое производство, связи нет.
            lines = instances(engine, uid)
            if len([line for line in lines if not line.startswith("       ")]) > 1:
                print(f"Движение дела по инстанциям (УИД {uid}):")
                print("\n".join(lines))
                print()

        # ВС и КС — добором до `--limit`: номера у них свои («5-КГ24-12-К2»,
        # «57-П/2026») и с кассационными не пересекаются.
        higher = higher_texts(engine, args.number, args.limit - len(rows))

        if not rows and not higher:
            # Разделяем два разных «нет»: дела не нашлось или текст не разобран.
            # Второе — законное состояние, а не сбой, и молчать о нём нельзя.
            print(
                f"текста нет: либо дела «{args.number}» нет в корпусе,"
                " либо его карточка ещё не разобрана"
            )
            return 1

        from .bodies import resolve_texts

        for row, body in zip(rows, resolve_texts(rows), strict=True):
            print(f"{row.case_number}  {row.court_domain}  {row.decision_date or '—'}")
            print(f"{row.judge or '—'} · {row.result or '—'}")
            print(row.card_url or "")
            print()
            print_instances(row.judicial_uid)
            print(body)
            print()
        for row in higher:
            print(f"{row['number']}  {row['court_domain']}  {row['decision_date'] or '—'}")
            print(f"{row['kind'] or '—'} · {' '.join((row['about'] or '—').split())[:200]}")
            print(row["url"])
            print()
            if row["court_domain"] == "www.vsrf.ru":
                print_instances(uid_of_supreme_act(engine, row["pdf_id"]))
            print(row["plain_text"])
            print()
        return 0

    if args.command == "search":
        from datetime import datetime

        from sqlalchemy import create_engine

        from .config import settings
        from .search import HIGHER, Query, run, run_higher, wants_higher

        def as_date(value):
            return datetime.strptime(value, "%d.%m.%Y").date() if value else None

        from .norms import parse_query

        norms: list[str] = []
        for value in args.norm or ():
            parsed = parse_query(value)
            if not parsed:
                # Неразобранную норму нельзя молча отбросить: запрос стал бы
                # шире, чем просили, а выдача — выглядеть ответом на него.
                print(
                    f"норма не разобрана: «{value}». Нужны номер статьи и кодекс:"
                    ' "ст. 333 ГК", "статья 12.8 КоАП", "61 ГПК"'
                )
                return 2
            norms += parsed

        engine = create_engine(settings.database_url)
        query = Query(
            courts=tuple(args.court or ()),
            cartoteki=tuple(args.cartoteka or ()),
            judges=tuple(args.judge or ()),
            results=tuple(args.result or ()),
            lower_courts=tuple(args.lower_court or ()),
            number=args.number,
            text=args.text,
            norms=tuple(norms),
            sort=args.sort,
            decided_from=as_date(args.decided_from),
            decided_to=as_date(args.decided_to),
            with_act=True if args.with_act else None,
            limit=args.limit,
            offset=args.offset,
        )
        # Спросили только про ВС или КС — основной корпус не трогаем:
        # «найдено 0 дел» про кассацию там было бы ответом не на тот вопрос.
        only_higher = bool(query.courts) and all(c in HIGHER for c in query.courts)
        for domain in wants_higher(query):
            top = run_higher(engine, query, domain)
            print(
                f"{HIGHER[domain].title}: найдено {top.total} актов, показано {len(top.rows)};"
                f" тексты разобраны у {top.texts_share:.0%}"
            )
            for row in top.rows:
                print(
                    f"  {(row['number'] or '—'):28} {domain:16}"
                    f" {str(row['decision_date'] or '—'):12} {row['kind'] or ''}"
                )
                if row["about"]:
                    print(f"       {' '.join(row['about'].split())[:160]}")
                if row.get("snippet"):
                    print(f"       {' '.join(row['snippet'].split())}")
                print(f"       {row['url']}")
            print()
        if only_higher:
            return 0

        found = run(engine, query, with_facets=args.facets)

        print(f"найдено {found.total} дел, показано {len(found.rows)}")
        # Раньше здесь стояло «индекс ещё наполняется». Индекс закрыт 25.08,
        # и с тех пор оговорка занижала корпус — ровно наоборот тому, ради
        # чего её ставили. Неполны теперь тексты, и только при поиске по ним
        # об этом и стоит говорить.
        if norms:
            print(f"нормы: {', '.join(norms)} — акт ссылается на каждую")
        if args.text and args.sort == "relevance":
            from .search import RANK_WINDOW

            print(
                "порядок: по плотности совпадения"
                + (
                    f" среди {RANK_WINDOW} самых свежих совпавших актов;"
                    " более старые — датами (--to) или --sort date"
                    if found.total > RANK_WINDOW
                    else ""
                )
            )
        elif args.text or norms:
            print("порядок: от свежих к старым")
        if args.text or norms:
            print(f"тексты разобраны у {found.texts_share:.0%} актов — это потолок поиска\n")
        else:
            print(f"это {found.collected_share:.1%} собранного индекса\n")
        for row in found.rows:
            act = {True: "акт есть", False: "акта нет", None: "акт не проверен"}[
                row["act_published"]
            ]
            print(
                f"  {row['case_number']:28} {row['court_domain']:16}"
                f" {str(row['decision_date'] or '—'):12} {act}"
                + (" · дошло до ВС" if row["in_supreme"] else "")
            )
            if row["judge"] or row["result"]:
                print(f"       {row['judge'] or '—'} · {(row['result'] or '—')[:70]}")
            if row.get("snippet"):
                print(f"       {' '.join(row['snippet'].split())}")
            # Ссылка — не украшение: цитата в процессуальном документе
            # обязана проверяться, а проверяется она карточкой на сайте суда.
            if row["card_url"]:
                print(f"       {row['card_url']}")
        for name, values in found.facets.items():
            print(f"\n{name}:")
            for value, count in values:
                print(f"  {count:>8}  {value[:70]}")
        return 0

    if args.command == "status":
        from sqlalchemy import create_engine, func, select

        from . import status as status_module
        from .config import settings

        engine = create_engine(settings.database_url)
        with engine.connect() as connection:
            now = connection.execute(select(func.now())).scalar_one()
        print(
            status_module.render(
                status_module.collect(engine, now=now),
                status_module.by_court(engine),
                now=now,
            )
        )
        return 0

    if args.command == "queue":
        from sqlalchemy import create_engine, func, select

        from .config import settings
        from .db.schema import harvest_task

        engine = create_engine(settings.database_url)
        with engine.connect() as connection:
            rows = connection.execute(
                select(
                    harvest_task.c.status,
                    func.count().label("заданий"),
                    func.min(harvest_task.c.window_from).label("от"),
                    func.max(harvest_task.c.window_to).label("до"),
                ).group_by(harvest_task.c.status)
            ).all()
        engine.dispose()
        if not rows:
            print("очередь пуста — сперва `plan`")
            return 0
        for row in rows:
            print(f"{row.status:<10} {row[1]:>6}  {row[2]} … {row[3]}")
        return 0

    if args.command == "catchup":
        import logging

        from .catchup import catchup

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        result = catchup(
            days=args.days,
            only_courts=args.court,
            bulk=not args.pilot,
            resume=args.resume,
            repair_since=args.repair_since,
        )
        print(
            f"окон {result.windows}, дел {result.cases}, ссылок на акты {result.acts}, "
            f"пропущено судов {result.skipped}, неудач {result.failed}"
        )
        for problem in result.problems:
            print(f"  {problem}")
        return 0

    if args.command == "archive":
        import logging

        from .archive import model_upload, push, raw_uploads
        from .config import settings

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        if not settings.s3_bucket:
            print("не задан бакет: HARVESTER_S3_BUCKET (и ключи доступа)")
            return 1

        from .s3 import S3Store

        store = S3Store()

        if args.restore:
            from .archive import pull

            restored = pull(store, settings.raw_root, limit=args.limit, dry_run=args.dry_run)
            print(f"скачано {restored.downloaded}, уже было {restored.skipped}")
            return 0

        if args.prune:
            from .archive import prune

            freed = prune(
                store,
                settings.raw_root,
                keep_free=args.keep_free,
                dry_run=args.dry_run,
            )
            print(
                f"удалено {freed.removed}, освобождено {freed.bytes_freed / 2**30:.1f} ГБ, "
                f"оставлено неподтверждённых {freed.kept}"
            )
            return 0

        uploads = list(raw_uploads(settings.raw_root))
        if args.model:
            weights = model_upload(Path("data/captcha-model.json"))
            if weights is not None:
                uploads.append(weights)

        result = push(store, uploads, dry_run=args.dry_run)
        print(
            f"выгружено {result.uploaded}, уже было {result.skipped}, "
            f"объём {result.bytes_sent / 2**20:.1f} МБ"
        )
        return 0

    if args.command == "run":
        import logging

        from .run import run_queue

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        totals = run_queue(
            only_courts=args.court,
            bulk=not args.pilot,
            limit_per_court=args.limit,
            max_hours=args.max_hours,
        )
        print(
            f"окон пройдено: {totals.windows}, дел {totals.cases}, ссылок на акты "
            f"{totals.acts}, неудач {totals.failed}, придержаний {totals.throttled}"
        )
        return 0

    if args.command == "cards":
        import logging

        from .cards import collect_cards, sweep_all

        if not args.court and not args.all:
            parser.error("нужен --court или --all")

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        since = _parse_date(args.since) if args.since else None
        if args.all:
            results = sweep_all(cartoteka_id=args.cartoteka, with_act=args.with_act, since=since)
        else:
            results = [
                collect_cards(
                    args.court,
                    limit=args.limit,
                    bulk=not args.pilot,
                    cartoteka_id=args.cartoteka,
                    with_act=args.with_act,
                    since=since,
                )
            ]
        for result in results:
            print(
                f"{result.court_domain}: карточек {result.cards} из {result.attempted}, "
                f"текстов {result.texts}, участников {result.participants}, "
                f"без текста {result.without_text}, ошибок {result.failed}, "
                f"осталось {result.remaining}"
            )
        if any(result.throttled for result in results):
            print("суд попросил перестать — продолжать после паузы")
            return 1
        return 0

    if args.command == "url":
        target = listing_url(
            court(args.court),
            cartoteka(args.cartoteka),
            DateAxis(args.axis),
            _parse_date(args.date_from),
            _parse_date(args.date_to),
            page=args.page,
        )
        print(target)
        print(f"# страниц при N делах: ceil(N / 25), напр. 530 → {page_count(530)}")
        return 0

    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
