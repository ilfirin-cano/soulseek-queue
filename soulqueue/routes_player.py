"""HTTP API для плеера: /api/v1, вход только с ключом. И управление этим ключом из веб-интерфейса."""
import hmac
import threading
import time

from flask import Blueprint, jsonify, request, send_file

from . import appupdate, autofill, catalog, navidrome, people, portions, prefs, singles, state, wave, waves
from .config import API_ACCESS_KEY, APP_REPOSITORY
from .db import person, save_settings, settings
from .routes_queue import abandon, json_body

bp = Blueprint("player", __name__, url_prefix="/api/v1")
key_bp = Blueprint("access_key", __name__)


def expected_digest():
    """Хеш ключа владельца; пусто, если ключа нет. Ключ из окружения важнее созданного в интерфейсе."""
    return people.digest(API_ACCESS_KEY) if API_ACCESS_KEY else settings()["api_access_key_hash"]


# Плеер опрашивает порцию каждые несколько секунд, поэтому в лог идут только изменившиеся ответы.
logged, logged_lock = {}, threading.Lock()
REPEAT_SECONDS = 600
OWNER_ONLY = "Эту настройку меняет владелец сервиса: она общая для всех."
AHEAD = 2     # с таким запасом в очереди плеер дождётся полного подбора


def note(key, text, repeat=None):
    """Записать обращение в лог подбора, если ответ на такое же обращение изменился или прошло repeat секунд."""
    now, key = time.time(), (person.get(), key)
    with logged_lock:
        before = logged.get(key)
        if before and before[0] == text and (repeat is None or now - before[1] < repeat):
            return
        if len(logged) > 500:
            logged.clear()
        logged[key] = text, now
    wave.log_event("api", text)


@bp.before_request
def check_key():
    """Впустить с ключом и запомнить, чей он: дальше всё делается для этого человека."""
    given, expected = people.digest(request.headers.get("X-API-Key", "")), expected_digest()
    if someone := people.by_digest(given):
        person.set(someone)
        return None
    if not expected:
        note("denied", "Обращение к /api/v1 отклонено: ключ доступа не создан", REPEAT_SECONDS)
        return jsonify(error="Ключ доступа ещё не создан. Создайте его в настройках приложения."), 401
    if not hmac.compare_digest(given, expected):
        note("denied", "Обращение к /api/v1 отклонено: неверный ключ", REPEAT_SECONDS)
        return jsonify(error="Неверный ключ доступа. Передайте его в заголовке X-API-Key."), 401
    return None


@bp.teardown_request
def forget_person(_):
    # Поток сервера обслужит ещё много запросов, в том числе от других.
    person.set("")


@bp.get("/status")
def status():
    """Проверка ключа и связи; running — номер порции, которая подбирается сейчас."""
    note("status", "GET /api/v1/status · проверка связи", REPEAT_SECONDS)
    return jsonify(ok=True, running=wave.any_run(), paused=state.pause_event.is_set(),
                   slskd_error=state.slskd_error, navidrome=navidrome.configured())


def asked_about(about):
    """О чём волна. Вместо исполнителя и названия плеер может прислать номер песни Navidrome."""
    if isinstance(about, dict) and about.get("navidrome_id") and about.get("kind") in ("track", "artist"):
        try:
            artist, title = navidrome.song(str(about["navidrome_id"])[:200])
        except RuntimeError as exc:
            raise ValueError(f"Песню не удалось найти. {exc}") from exc
        about = {"kind": about["kind"], "artist": artist, "title": title}
    return wave.checked_about(about)


def request_id(body):
    """Номер заказа, который придумал плеер. С ним повтор того же заказа ничего не начинает заново."""
    value = body.get("request")
    return str(value)[:100] if value else None


def quick_part(body):
    """Сколько треков взять из первых ответов. Пока у плеера впереди есть музыка, подбор ждёт все ответы: так он точнее."""
    try:
        return 0 if int(body.get("ahead", 0)) >= AHEAD else wave.QUICK
    except (TypeError, ValueError) as exc:
        raise ValueError("ahead — число треков, оставшихся в очереди.") from exc


@bp.post("/wave")
def start():
    """Заказать следующую порцию. Пока одна подбирается, вторая не начинается."""
    body, at = json_body(), time.time()
    sent = ", ".join(f"{name}: {body[name]}" for name in ("limit", "level", "source", "source_shares", "about", "ahead", "fresh") if name in body)[:300]
    # Строка пишется после запуска: новый подбор начинает подробный лог заново.
    asked = f"POST /api/v1/wave · {sent or 'без параметров'}"
    try:
        fresh = body.get("fresh") is True and not body.get("about")
        level = str(body.get("level") or wave.saved_level(body.get("about")))
        wave.checked(body.get("limit", 15), level, str(body.get("source", "auto")), body.get("source_shares"))
        about, quick = asked_about(body.get("about")), quick_part(body)

        def place():
            if not about and not fresh and (waiting := autofill.shared_portion()):
                return waiting, False
            placed = wave.start(body.get("limit", 15), level, str(body.get("source", "auto")),
                                shares=body.get("source_shares"), about=about, quick=quick, fresh=fresh)
            if fresh and placed[1]:
                autofill.started_over(placed[0])
            elif not about:
                autofill.asked_for()
            return placed
        portion_id, started = portions.once(request_id(body), place)
    except (TypeError, ValueError) as exc:
        wave.log_event("api", f"{asked} → отклонено: {exc}"[:600], at)
        return jsonify(error=str(exc)), 400
    wave.log_event("api", f"{asked} → {'начат подбор' if started else 'новый подбор не нужен'}, порция {portion_id[:8]}", at)
    return jsonify(id=portion_id, started=started), 202


@bp.post("/wave/<portion_id>/more")
def more(portion_id):
    """Дописать в сохранённую волну по запросу ещё треков."""
    asked = f"POST /api/v1/wave/{portion_id[:8]}/more"
    try:
        body = json_body()
        about, quick = asked_about(body.get("about")), quick_part(body)

        def place():
            begun = autofill.extend(portion_id, about, quick)
            return (None, None) if begun is None else (portion_id, begun)
        started = portions.once(request_id(body), place)[1]
    except ValueError as exc:
        wave.log_event("api", f"{asked} → отклонено: {exc}"[:600])
        return jsonify(error=str(exc)), 400
    if started is None:
        wave.log_event("api", f"{asked} → отклонено: этой волны больше нет")
        return jsonify(error="Этой волны больше нет: её начали заново, убрали или заменила другая."), 409
    wave.log_event("api", f"{asked} → {'начат подбор продолжения' if started else 'прежние треки ещё в работе, новый подбор не нужен'}")
    return jsonify(id=portion_id, started=started), 202


@bp.get("/wave/mine")
def mine():
    """Что сейчас в «Моей волне», даже если порцию заказало автопополнение."""
    result = autofill.mine()
    note("mine", f"GET /api/v1/wave/mine → {'подбирается, ' if result['picking'] else ''}готово {len(result['tracks'])}, "
                 f"ещё в работе {len(result['pending'])}")
    return jsonify(result)


@bp.get("/wave/list")
def saved():
    """Волны по запросу, которые хранит сервис: каждую можно слушать дальше с того же места."""
    result = autofill.saved_waves()
    note("saved", f"GET /api/v1/wave/list → волн {len(result)}")
    return jsonify(waves=result, limit=waves.limit())


@bp.delete("/wave/<portion_id>")
def forget(portion_id):
    """Убрать сохранённую волну. Файлы остаются, повторная просьба ничего не меняет."""
    one = waves.by_run(portion_id)
    if one:
        name = autofill.watched_request(one).name
        autofill.forget_wave(one)
        wave.log_event("api", f"DELETE /api/v1/wave/{portion_id[:8]} → убрана {name}"[:600])
    return jsonify(removed=bool(one))


@bp.put("/wave/<kind>/order")
def reorder(kind):
    """Запомнить порядок, в котором плеер играет волну: слушатель переставил треки в очереди. kind — mine, request или номер волны."""
    songs = json_body().get("navidrome_ids")
    if not isinstance(songs, list) or not all(isinstance(song, str) for song in songs):
        return jsonify(error="navidrome_ids — список номеров песен в новом порядке."), 400
    if not (watched := autofill.watched_wave(kind)):
        return jsonify(error="Такой волны нет."), 404
    changed = autofill.reorder(watched, songs[:1000])
    if changed:
        wave.log_event("api", f"PUT /api/v1/wave/{kind}/order → {watched.name}: порядок треков изменён")
    return jsonify(changed=changed)


@bp.delete("/wave/<kind>/tracks/<song_id>")
def remove_track(kind, song_id):
    """Убрать один трек из плейлиста волны. Файл остаётся, а повторная просьба ничего не меняет."""
    if not (watched := autofill.watched_wave(kind)):
        return jsonify(error="Такой волны нет."), 404
    try:
        title = autofill.remove(watched, song_id)
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 502
    if title:
        wave.log_event("api", f"DELETE /api/v1/wave/{kind}/tracks → {watched.name}: убран {title}"[:600])
    return jsonify(removed=bool(title))


@bp.get("/waves")
def kinds():
    """Какие бывают волны и как они настроены: новая волна появляется в плеере без его обновления."""
    note("waves", "GET /api/v1/waves · список волн", REPEAT_SECONDS)
    return jsonify(waves=wave.catalog(), levels=[{"id": level, "title": title} for level, title in wave.LEVELS.items()],
                   sources=[{"id": name, "title": title} for name, title in wave.NAMES.items()],
                   source_shares=prefs.source_shares(), editable=prefs.editable())


@bp.put("/waves/<kind>")
def tune(kind):
    """Запомнить настройки одной волны. Они действуют и на автопополнение, и на продолжение."""
    body = json_body()
    given = {name: body[name] for name in ("level", "source_shares", "own_share") if name in body}
    if given.keys() - {"level"} and not prefs.editable():
        return jsonify(error=OWNER_ONLY), 403
    try:
        wave.tune(kind, given)
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400
    wave.log_event("api", f"PUT /api/v1/waves/{kind} → {', '.join(f'{name}: {value}' for name, value in given.items())}"[:600])
    return jsonify(next(item for item in wave.catalog() if item["kind"] == kind))


@bp.get("/settings")
def get_settings():
    """Общие настройки подбора вместе с описанием: плеер показывает их, не зная заранее, какие они бывают."""
    note("settings", "GET /api/v1/settings · настройки подбора", REPEAT_SECONDS)
    return jsonify(prefs.listing())


@bp.patch("/settings")
def change_settings():
    """Изменить несколько настроек сразу: {"stock": 20}. Если хоть одна неверна, не меняется ни одна."""
    if not prefs.editable():
        return jsonify(error=OWNER_ONLY), 403
    body = json_body()
    try:
        prefs.change(body)
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400
    wave.log_event("api", f"PATCH /api/v1/settings → {', '.join(f'{name}: {value}' for name, value in body.items())}"[:600])
    return jsonify(prefs.listing())


@bp.get("/wave/<portion_id>")
def portion(portion_id):
    result = portions.payload(portion_id)
    if result is None:
        note("missing", f"GET /api/v1/wave/{portion_id[:8]} → порция не найдена")
        return jsonify(error="Порция не найдена."), 404
    waiting = sum(item["state"] in portions.PENDING for item in result["items"])
    note(portion_id, f"GET /api/v1/wave/{portion_id[:8]} → {'подбирается, ' if result['picking'] else ''}треков {len(result['items'])}, "
                     f"готово {result['ready']}, ещё в работе {waiting}")
    return jsonify(result)


@bp.get("/search")
def search():
    """Найти песню или исполнителя в открытых каталогах, даже если их нет в библиотеке. Опечатки исправляют сами каталоги."""
    query, kind = request.args.get("q", ""), request.args.get("kind", "track")
    asked = f"GET /api/v1/search · {'исполнитель' if kind == 'artist' else 'песня'}: {query[:100]}"
    try:
        items, errors = catalog.find(query, kind)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    wave.log_event("api", f"{asked} → найдено {len(items)}{'. ' + '; '.join(errors) if errors else ''}"[:600])
    if not items and len(errors) == len(catalog.CATALOGS):
        return jsonify(error="Каталоги не ответили: " + "; ".join(errors)), 502
    return jsonify(items=items, errors=errors)


@bp.get("/downloads")
def downloads():
    """Отдельные треки, заказанные из поиска, и что с ними сейчас."""
    result = singles.listing()
    counts = [item["state"] for item in result["items"]]
    note("downloads", f"GET /api/v1/downloads → готово {counts.count('ready')}, ещё в работе {sum(value in portions.PENDING for value in counts)}")
    return jsonify(result)


@bp.post("/downloads")
def download():
    """Найти в Soulseek и скачать один трек. Повторный запрос о том же треке второй загрузки не начинает."""
    body, at = json_body(), time.time()
    try:
        item, started = singles.order(body.get("artist"), body.get("title"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    wave.log_event("api", f"POST /api/v1/downloads · {item['artist']} — {item['title']} → {'скачиваю' if started else 'уже есть'}"[:600], at)
    return jsonify(item=item, started=started), 202


@bp.get("/app")
def app_build():
    """Последняя сборка плеера. downloading — сервис ещё забирает более новую, спросите через пару секунд."""
    appupdate.check()
    result = appupdate.state()
    build = result["latest"] and result["latest"]["build"]
    note("app", f"GET /api/v1/app → сборка {build or 'не найдена'}{', скачивается новая' if result['downloading'] else ''}"
                f"{'. ' + result['problem'] if result['problem'] else ''}"[:600])
    return jsonify(result)


@bp.get("/app/<int:build>.apk")
def app_file(build):
    wave.log_event("api", f"GET /api/v1/app/{build}.apk · телефон скачивает сборку")
    return send_app(build)


def send_app(build):
    path = appupdate.apk(build)
    if not path:
        return jsonify(error="Этой сборки уже нет, проверьте обновления ещё раз."), 404
    return send_file(path, mimetype="application/vnd.android.package-archive", as_attachment=True, download_name=path.name)


@key_bp.get("/api/app")
def app_state():
    """То же для веб-интерфейса, но без обращения к GitHub."""
    return jsonify(enabled=bool(APP_REPOSITORY), **appupdate.state())


@key_bp.post("/api/app/check")
def app_check():
    appupdate.check(force=True)
    return app_state()


@key_bp.get("/api/app/<int:build>.apk")
def app_download(build):
    return send_app(build)


@key_bp.get("/api/access-key")
def key_state():
    return jsonify(set=bool(expected_digest()), from_env=bool(API_ACCESS_KEY))


@key_bp.post("/api/access-key")
def create_key():
    """Создать ключ или заменить прежний. Сам ключ виден только в этом ответе."""
    if API_ACCESS_KEY:
        return jsonify(error="Ключ задан переменной API_ACCESS_KEY, поменяйте его там."), 409
    key = people.new_key()
    save_settings({"api_access_key_hash": people.digest(key)})
    return jsonify(key=key), 201


@key_bp.delete("/api/access-key")
def delete_key():
    if API_ACCESS_KEY:
        return jsonify(error="Ключ задан переменной API_ACCESS_KEY, уберите его там."), 409
    save_settings({"api_access_key_hash": ""})
    return jsonify(ok=True)


@key_bp.get("/api/people")
def list_people():
    """Другие пользователи; problem — почему сервис не может прочитать их прослушивания."""
    return jsonify(people=people.listing(), problem=people.handover["error"])


@key_bp.post("/api/people")
def add_person():
    """Добавить пользователя Navidrome. Ключ виден только в этом ответе; у уже добавленного меняется лишь пароль, и ключа нет."""
    body = json_body()
    try:
        person_id, key = people.add(body.get("username"), body.get("password"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(id=person_id, key=key), 201 if key else 200


@key_bp.post("/api/people/<person_id>/key")
def replace_person_key(person_id):
    key = people.replace_key(person_id)
    return (jsonify(key=key), 201) if key else (jsonify(error="Пользователь не найден."), 404)


@key_bp.delete("/api/people/<person_id>")
def remove_person(person_id):
    """Убрать пользователя вместе с его плейлистами. Скачанные файлы остаются."""
    tracks = people.remove(person_id)
    if tracks is None:
        return jsonify(error="Пользователь не найден."), 404
    state.cleanup_pool.submit(abandon, tracks)
    state.queue_event.set()
    return jsonify(ok=True)
