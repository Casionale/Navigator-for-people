"""Navigator API Capturer Web — лёгкий веб интерфейс (MVP) к booking.dop29.ru."""

import functools
import io
import os
import json
import random
import re
import datetime
import threading
import time
import urllib.request
import urllib.error
from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    session,
    flash,
    jsonify,
    g,
    send_from_directory,
    send_file,
)

# Excel (КТП): импорт/экспорт не должен ронять приложение, если пакета нет.
try:
    from openpyxl import Workbook, load_workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation
    _OPENPYXL_OK = True
except ImportError:  # pragma: no cover
    Workbook = load_workbook = None
    Alignment = Font = PatternFill = DataValidation = None
    _OPENPYXL_OK = False

# Word (диагностика): тоже не должен ронять приложение при отсутствии пакета.
try:
    from docx import Document as DocxDocument
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt
    _DOCX_OK = True
except ImportError:  # pragma: no cover
    DocxDocument = None
    WD_ALIGN_PARAGRAPH = WD_BREAK = OxmlElement = qn = Inches = Pt = None
    _DOCX_OK = False

from navigator import NavigatorClient, NavigatorError, NavigatorAuthError

app = Flask(__name__)
app.config["SECRET_KEY"] = "nav-web-mvp-secret-key"  # меняется на проде
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024

# Серверный кэш клиентов: sid -> NavigatorClient
_clients = {}

# Админ-клиенты (используются ТОЛЬКО для админ-возможностей,
# например «Принудительная заявка»): sid -> NavigatorClient
_admin_clients = {}

# Текущая версия приложения (единый источник — файл VERSION)
APP_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_app_version():
    try:
        with open(os.path.join(APP_DIR, "VERSION"), encoding="utf-8") as f:
            v = (f.read() or "").strip()
            return v or "beta"
    except OSError:
        return "beta"


APP_VERSION = _load_app_version()


@app.after_request
def _no_cache(resp):
    # интерфейс живой — не даём браузеру кэшировать устаревшие HTML/CSS,
    # иначе после правок пользователь видит «пустые» ячейки
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.route("/favicon.ico")
def favicon():
    """Иконка вкладки: браузеры часто запрашивают её из корня сайта."""
    return send_from_directory(
        os.path.join(APP_DIR, "static", "img"), "favicon.ico",
        mimetype="image/vnd.microsoft.icon",
    )


def get_client():
    """Клиент текущей сессии (с авторизацией, если ещё нет)."""
    sid = session.get("sid")
    if sid and sid in _clients:
        c = _clients[sid]
        if not c.access_token:
            raise NavigatorAuthError("Сессия истекла — войдите заново")
        return c
    raise NavigatorAuthError("Сессия истекла — войдите заново")


def get_admin_client():
    """Отдельный клиент администратора для админ-возможностей.

    Создаётся при входе в мини-модалку «Войти как администратор» и
    используется ТОЛЬКО в админ-эндпоинтах (forced_*), никогда — для
    обычного интерфейса. Если админ не вошёл — возвращает обычный клиент.
    """
    sid = session.get("sid")
    ac = _admin_clients.get(sid)
    if ac and ac.access_token:
        return ac
    return get_client()


def _has_admin_client():
    """Есть ли РЕАЛЬНЫЙ админ-клиент в памяти (а не только cookie-сессия).

    Клиент живёт в процессе и теряется при рестарте сервера, тогда как
    session['admin_email'] сохраняется в cookie. Поэтому «вошёл ли админ»
    надо проверять по этому признаку, а не по session.
    """
    sid = session.get("sid")
    ac = _admin_clients.get(sid)
    return bool(ac and ac.access_token)


LOGIN_INI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "login.ini")


def _load_enroll_year():
    """Год набора (счётчики новых/принятых заявок) из 4-й строки login.ini.

    Независим от года посещаемости (self.year): заявки на зачисление в
    следующем году регистрируются под годом набора. Если в файле нет 4-й
    строки — вернёт None, и будет использован текущий год входа.
    """
    try:
        with open(LOGIN_INI, encoding="utf-8") as f:
            lines = [l.strip() for l in f if l.strip()]
        if len(lines) >= 4:
            return lines[3]
    except OSError:
        pass
    return None


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("sid") or session["sid"] not in _clients:
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


def _drop_session():
    """Сбрасывает серверную сессию текущего пользователя."""
    sid = session.get("sid")
    _clients.pop(sid, None)
    _admin_clients.pop(sid, None)
    session.clear()


def safe(fn):
    """Обёртка над вьюхами: аккуратно обрабатывает ошибки Navigator.

    Важно: НЕЛЬЗЯ делать редирект на главную из самой главной — это даёт
    бесконечное «циклическое перенаправление» (ERR_TOO_MANY_REDIRECTS),
    когда ошибка устойчивая. Поэтому:
      * ошибка авторизации -> сброс сессии и переход на /login;
      * прочие ошибки на главной -> страница ошибки (без редиректа);
      * прочие ошибки на других страницах -> flash + редирект на главную;
      * для /api/* всегда отдаём JSON, а не HTML-редирект.
    """
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        is_api = request.path.startswith("/api/")
        try:
            return fn(*args, **kwargs)
        except NavigatorAuthError:
            _drop_session()
            if is_api:
                return jsonify({"ok": False, "error": "Сессия истекла — войдите заново"}), 401
            flash("Сессия истекла — войдите заново", "error")
            return redirect(url_for("login"))
        except NavigatorError as e:
            if is_api:
                return jsonify({"ok": False, "error": str(e)}), 502
            flash(str(e), "error")
            if request.endpoint == "index":
                return render_template("error.html", message=str(e)), 502
            return redirect(url_for("index"))
    return wrapped


def _num(v):
    """Безопасное приведение значения API к int (0 при мусоре)."""
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def enrich_groups(client, groups):
    """Дополняет каждый объект группы счётчиками заявок и макс. учеников.

    Ставит атрибуты:
      _initial  — новых заявок (статус initial),
      _approve  — принятых (статус approve),
      _enrolled — уже зачисленных (статус study / обучаются),
      _max      — max учеников в группе (сначала размер группы `size`,
                  иначе max_persons программы).
    При ошибке получения данных атрибуты остаются None — страница не падает.
    """
    stats_ok = False
    try:
        stats = client.get_group_order_stats([g.get("id") for g in groups])
        stats_ok = True
    except Exception:
        stats = {}
    try:
        max_by_event = client.get_max_persons_by_event()
    except Exception:
        max_by_event = {}
    for g in groups:
        gid = str(g.get("id"))
        if stats_ok:
            c = stats.get(gid, {}) or {}
            # у группы без заявок это 0, а не «нет данных»
            g["_initial"] = c.get("initial", 0)
            g["_approve"] = c.get("approve", 0)
            g["_enrolled"] = c.get("study", 0)
        else:
            g["_initial"] = None
            g["_approve"] = None
            g["_enrolled"] = None
        g["_max"] = None
        # размер группы (size) — истинная вместимость группы; иначе max_persons программы
        raw = g.get("size")
        try:
            sz = int(float(raw)) if raw not in (None, "", "0", 0) else None
        except (TypeError, ValueError):
            sz = None
        if sz:
            g["_max"] = sz
        else:
            g["_max"] = (max_by_event or {}).get(str(g.get("event_id")))


# ------------------------------------------------------------------ авторизация
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip()
        password = request.form.get("password") or ""
        year = (request.form.get("year") or "2026").strip()
        if not email or not password:
            flash("Укажите логин и пароль", "error")
            return render_template("login.html")
        enroll_year = _load_enroll_year() or year
        client = NavigatorClient(email, password, year, enroll_year=enroll_year)
        try:
            user = client.login()
        except NavigatorError as e:
            flash(f"Ошибка входа: {e}", "error")
            return render_template("login.html")

        sid = session.pop("_new_sid", None)
        try:
            import secrets
            sid = sid or secrets.token_hex(16)
        except Exception:
            sid = sid or email
        _clients[sid] = client
        session["sid"] = sid
        session["email"] = email
        session["user_name"] = (user or {}).get("name", email)
        flash("Вы вошли в систему", "ok")
        return redirect(url_for("index"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    sid = session.pop("sid", None)
    _clients.pop(sid, None)
    _admin_clients.pop(sid, None)
    session.clear()
    return redirect(url_for("login"))


# ------------------------------------------------------------------ вход администратора (мини-модалка)
@app.route("/api/admin_login", methods=["POST"])
@login_required
def api_admin_login():
    """Вход администратора для админ-возможностей (принудительная заявка).

    Создаёт ОТДЕЛЬНЫЙ клиент навигатора, который используется только в
    админ-эндпоинтах. Обычный интерфейс (главная, заявки, посещаемость)
    продолжает работать под обычным аккаунтом — чужие данные не подмешиваются.
    """
    try:
        data = request.get_json(silent=True) or {}
    except Exception:
        data = {}
    email = (data.get("email") or "").strip()
    password = data.get("password") or ""
    year = (data.get("year") or "").strip()
    if not email or not password:
        return jsonify({"ok": False, "error": "Укажите логин и пароль"}), 400
    if not year:
        base = _clients.get(session.get("sid"))
        year = base.year if base else "2026"

    # год набора подтягиваем как при основном входе
    enroll_year = data.get("enroll_year") or _load_enroll_year() or year
    admin = NavigatorClient(email, password, year, enroll_year=enroll_year)
    try:
        user = admin.login()
    except NavigatorError as e:
        return jsonify({"ok": False, "error": f"Ошибка входа: {e}"}), 401

    sid = session["sid"]
    _admin_clients[sid] = admin
    session["admin_email"] = email
    session["admin_name"] = (user or {}).get("name", email)
    return jsonify({"ok": True, "email": email, "name": session["admin_name"]})


@app.route("/api/admin_logout", methods=["POST"])
@login_required
def api_admin_logout():
    sid = session.get("sid")
    _admin_clients.pop(sid, None)
    session.pop("admin_email", None)
    session.pop("admin_name", None)
    return jsonify({"ok": True})


@app.route("/api/admin_status")
@login_required
def api_admin_status():
    """Реальное состояние админ-входа (по клиенту в памяти, а не по cookie)."""
    return jsonify({
        "ok": True,
        "active": _has_admin_client(),
        "email": session.get("admin_email", ""),
        "name": session.get("admin_name", ""),
    })


@app.context_processor
def inject_globals():
    return {
        "current_user": session.get("user_name", ""),
        "current_year": _client_year(),
        "academic_years": _academic_years(),
        "app_version": APP_VERSION,
        "admin_email": session.get("admin_email", ""),
        "admin_name": session.get("admin_name", ""),
        "admin_active": _has_admin_client(),
    }


def _client_year():
    sid = session.get("sid")
    c = _clients.get(sid)
    return c.year if c else "2026"


def _academic_years():
    try:
        c = get_client()
        return c.get_academic_years()
    except NavigatorError:
        return []


@app.route("/api/refresh", methods=["POST"])
@login_required
def api_refresh():
    """Полный сброс серверного кэша сессии (кнопка «жёсткого» обновления).

    Кэш живёт в памяти процесса на каждый клиент сессии; после операций
    записи он инвалидируется не полностью, поэтому нужен ручной сброс.
    """
    sid = session.get("sid")
    cleared = 0
    for c in (_clients.get(sid), _admin_clients.get(sid)):
        if c is not None:
            c._invalidate()
            cleared += 1
    return jsonify({"ok": True, "cleared": cleared})


@app.route("/set_year", methods=["POST"])
@login_required
def set_year():
    """Сменить учебный год текущей сессии и сбросить кэш клиента."""
    year = (request.form.get("year") or "").strip()
    sid = session.get("sid")
    c = _clients.get(sid)
    if not c:
        return jsonify({"ok": False, "error": "не авторизован"}), 401
    if not year:
        return jsonify({"ok": False, "error": "нет года"}), 400
    c.year = year
    c._invalidate()
    return jsonify({"ok": True, "year": year})


# ------------------------------------------------------------------ главная
@app.route("/")
@login_required
@safe
def index():
    client = get_client()
    groups = client.get_groups()
    programs = client.get_programs()

    # группировка групп по программам
    by_program = {}  # program_id -> {program: ..., groups: [...]}
    for g in groups:
        pid = str(g.get("event_id"))
        if pid not in by_program:
            prog = next((p for p in programs if str(p.get("id")) == pid), None)
            by_program[pid] = {"id": pid, "program": prog, "groups": []}
        by_program[pid]["groups"].append(g)

    enrich_groups(client, groups)

    # ---------------------------------------------------- дашборд: метрики
    dash = {
        "groups": len(groups),
        "programs": len(by_program),
        "children": sum(_num(g.get("_enrolled")) for g in groups),
        "initial": sum(_num(g.get("_initial")) for g in groups),
        "approve": sum(_num(g.get("_approve")) for g in groups),
        "capacity": sum(_num(g.get("_max")) for g in groups),
    }
    dash["free"] = max(dash["capacity"] - dash["children"], 0)

    # группы с новыми заявками — требуют обработки
    attention = [g for g in groups if _num(g.get("_initial")) > 0]
    attention.sort(key=lambda g: _num(g.get("_initial")), reverse=True)

    # группы без обучающихся
    empty_groups = [g for g in groups if _num(g.get("_enrolled")) == 0]
    empty_groups.sort(key=lambda g: (g.get("name") or ""))

    # заполненность по программам
    prog_rows = {}
    for g in groups:
        pid = str(g.get("event_id"))
        prog = by_program.get(pid, {}).get("program")
        pname = (prog.get("name") if prog else None) or g.get("program_name") or ("Программа #" + pid)
        row = prog_rows.setdefault(pname, {"name": pname, "groups": 0, "children": 0, "capacity": 0})
        row["groups"] += 1
        row["children"] += _num(g.get("_enrolled"))
        row["capacity"] += _num(g.get("_max"))
    prog_rows = sorted(prog_rows.values(), key=lambda r: r["children"], reverse=True)

    return render_template(
        "index.html",
        groups=groups,
        programs=programs,
        by_program=by_program,
        selected_group=request.args.get("group"),
        dash=dash,
        attention=attention,
        empty_groups=empty_groups,
        prog_rows=prog_rows,
    )


def _dash_day_cancelled(d):
    """True, если у даты занятий активно исключение type=cancel."""
    exclusions = d.get("exclusions") or []
    return any(isinstance(e, dict) and e.get("type") == "cancel" and e.get("is_active")
               for e in exclusions)


def _dash_times(d):
    out = []
    for t in d.get("times") or []:
        st = t.get("start") or ""
        en = t.get("end") or ""
        out.append({
            "start": st[11:16] if len(st) >= 16 else st,
            "end": en[11:16] if len(en) >= 16 else en,
        })
    return out


def _dash_item(g, d, pnames):
    return {
        "group_id": g.get("id"),
        "group_name": g.get("name"),
        "program": pnames.get(str(g.get("event_id"))) or g.get("program_name"),
        "teacher": g.get("teacher"),
        "times": _dash_times(d),
    }


@app.route("/api/dashboard_today")
@login_required
@safe
def api_dashboard_today():
    """Занятия на выбранный день по всем группам (ленивая догрузка дашборда).

    Параметры (взаимоисключающие):
      * ``date=YYYY-MM-DD`` — конкретный день;
      * ``offset=N`` — сдвиг в днях от сегодня (0 — сегодня, 1 — завтра).
    Отменённые дни (активное исключение type=cancel) пропускаем.
    """
    client = get_client()
    groups = client.get_groups()
    programs = client.get_programs()
    pnames = {str(p.get("id")): p.get("name") for p in programs}
    today = time_now("%Y-%m-%d")
    date_arg = (request.args.get("date") or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", date_arg):
        day = date_arg
    else:
        try:
            offset = int(request.args.get("offset") or 0)
        except (TypeError, ValueError):
            offset = 0
        day = today
        if offset:
            try:
                base = datetime.datetime.strptime(today, "%Y-%m-%d").date()
                day = (base + datetime.timedelta(days=offset)).strftime("%Y-%m-%d")
            except Exception:
                pass
    month = day[:7]
    items = []
    for g in groups:
        gid = g.get("id")
        try:
            dates = client.get_dates(gid, month)
        except Exception:
            continue
        for d in dates or []:
            if (d.get("date") or "")[:10] != day:
                continue
            if _dash_day_cancelled(d):
                continue
            if not (d.get("times")):
                continue
            items.append(_dash_item(g, d, pnames))
    items.sort(key=lambda it: (it["times"][0]["start"] if it["times"] else "99:99"))
    return jsonify({"ok": True, "date": day, "items": items})


@app.route("/api/dashboard_days")
@login_required
@safe
def api_dashboard_days():
    """Ближайшие дни с занятиями по всем группам (для ленты дат на дашборде).

    Идём вперёд от сегодня на горизонт (150 дней), собираем уникальные
    даты, где хотя бы в одной группе есть занятие (не отменённое), сортируем
    и ограничиваем количество. Сегодня/завтра добавляет фронтенд.
    """
    horizon = 150
    client = get_client()
    groups = client.get_groups()
    today = time_now("%Y-%m-%d")
    try:
        base = datetime.datetime.strptime(today, "%Y-%m-%d").date()
        date_end = (base + datetime.timedelta(days=horizon)).strftime("%Y-%m-%d")
    except Exception:
        date_end = today
    days = set()
    for g in groups:
        gid = g.get("id")
        try:
            dates = client.get_dates_range(gid, today, date_end)
        except Exception:
            continue
        for d in dates or []:
            dd = (d.get("date") or "")[:10]
            if not dd or dd < today:
                continue
            if _dash_day_cancelled(d) or not (d.get("times")):
                continue
            days.add(dd)
    days = sorted(days)[:24]
    return jsonify({"ok": True, "today": today, "days": days})


# ------------------------------------------------------------------ посещаемость (выбор группы)
@app.route("/attendance")
@login_required
@safe
def attendance():
    client = get_client()
    groups = client.get_groups()
    programs = client.get_programs()
    by_program = {}
    for g in groups:
        pid = str(g.get("event_id"))
        if pid not in by_program:
            prog = next((p for p in programs if str(p.get("id")) == pid), None)
            by_program[pid] = {"id": pid, "program": prog, "groups": []}
        by_program[pid]["groups"].append(g)
    enrich_groups(client, groups)
    return render_template("attendance.html", groups=groups, by_program=by_program)


# ------------------------------------------------------------------ страница группы
@app.route("/group/<int:group_id>")
@login_required
@safe
def group_page(group_id):
    client = get_client()
    group = client.get_group(group_id)
    tab = request.args.get("tab", "attendance")
    month = request.args.get("month", "") or time_now("%Y-%m")

    # название программы группы и список всех групп (для быстрого перехода)
    all_groups = list(client.get_groups())
    event_id = group.get("event_id") if isinstance(group, dict) else None
    program_name = None
    in_list = False
    for g in all_groups:
        if str(g.get("id")) == str(group_id):
            program_name = g.get("program_name")
            in_list = True
            break
    if not program_name and event_id is not None:
        try:
            program_name = (client.get_program(event_id) or {}).get("name")
        except Exception:
            program_name = None
    if not in_list and isinstance(group, dict):
        all_groups.append({
            "id": group_id,
            "name": group.get("name"),
            "event_id": event_id,
            "program_name": program_name,
        })
    groups_by_program = {}
    for g in all_groups:
        pn = g.get("program_name") or ("Программа #" + str(g.get("event_id")))
        groups_by_program.setdefault(pn, []).append(g)
    groups_by_program = sorted(groups_by_program.items(), key=lambda kv: kv[0].lower())

    # другие группы той же программы (для переноса КТП)
    sibling_groups = []
    try:
        cur_event = str((group or {}).get("event_id"))
        for g in all_groups:
            if str(g.get("id")) == str(group_id):
                continue
            if str(g.get("event_id")) == cur_event:
                sibling_groups.append(g)
    except Exception:
        sibling_groups = []

    # заявки показываем под годом набора (enroll_year), а не под годом
    # посещаемости: новые/принятые заявки регистрируются на год набора
    orders = client.get_orders(group_id=group_id, academic_year=client.enroll_year)

    members = []
    dates = []
    lessons = []
    schedule = []
    attendance_matrix = []

    if tab == "attendance" or not tab:
        members = client.get_members(group_id, month)
        dates = client.get_dates(group_id, month)
        attendance_matrix = build_attendance_matrix(client, members, dates, month)
    elif tab == "ktp":
        lessons = client.get_lessons(group_id, month)
    elif tab == "schedule":
        # расписание берём из детального объекта группы (поле ``schedule``),
        # т.к. сам endpoint eventGroupSchedule в этом захвате отдал пусто
        schedule = group.get("schedule") or [] if isinstance(group, dict) else []

    # флаг доступности копирования расписания из прошлого года
    schedule_copy_prev_available = False
    schedule_exists = {}
    if isinstance(group, dict):
        schedule_copy_prev_available = bool(group.get("schedule_copy_prev_available"))
        schedule_exists = group.get("schedule_exists") or {}

    # словари для перевода кодов настроек группы/заявок в названия
    dictionaries = {
        "type": dict_map(client.get_dictionary("eventGroupType")),
        "financing_source": dict_map(client.get_dictionary("eventGroupFinancingSource")),
        "budget_type": dict_map(client.get_dictionary("eventGroupBudgetTypes")),
        "offbudget_type": dict_map(client.get_dictionary("eventGroupOffBudgetTypes")),
        "sport_stage": dict_map(client.get_dictionary("sportStages")),
    }
    cancel_reasons = client.get_cancel_reasons()
    deduct_reasons = client.get_cancel_reasons("study")
    subjects = client.get_event_group_subjects(group_id)

    all_states = client.get_status_dictionary()
    prev_month, next_month = month_nav(month)

    return render_template(
        "group.html",
        group=group,
        program_name=program_name,
        groups_by_program=groups_by_program,
        members=members,
        dates=dates,
        lessons=lessons,
        orders=orders,
        schedule=schedule,
        schedule_copy_prev_available=schedule_copy_prev_available,
        schedule_exists=schedule_exists,
        attendance_matrix=attendance_matrix,
        all_states=all_states,
        dictionaries=dictionaries,
        cancel_reasons=cancel_reasons,
        deduct_reasons=deduct_reasons,
        subjects=subjects,
        sibling_groups=sibling_groups,
        tab=tab,
        month=month,
        prev_month=prev_month,
        next_month=next_month,
        month_label=month_label(month),
    )


@app.route("/group/<int:group_id>/attendance_section")
@login_required
@safe
def attendance_section(group_id):
    """Частчный рендер панели посещаемости (без перезагрузки страницы).

    Используется после добавления/отмены дня, чтобы обновить грид на месте.
    """
    client = get_client()
    month = request.args.get("month", "") or time_now("%Y-%m")
    group = client.get_group(group_id)
    members = client.get_members(group_id, month)
    dates = client.get_dates(group_id, month)
    attendance_matrix = build_attendance_matrix(client, members, dates, month)
    prev_month, next_month = month_nav(month)
    return render_template(
        "_attendance_panel.html",
        group=group,
        attendance_matrix=attendance_matrix,
        month=month,
        prev_month=prev_month,
        next_month=next_month,
        month_label=month_label(month),
    )


def time_now(fmt):
    import time
    return time.strftime(fmt)


def month_nav(month):
    """Вернуть (предыдущий, следующий) месяц вида 'YYYY-MM'."""
    y, m = int(month[:4]), int(month[5:7])
    pm = f"{y:04d}-{m-1:02d}" if m > 1 else f"{y-1:04d}-12"
    nm = f"{y:04d}-{m+1:02d}" if m < 12 else f"{y+1:04d}-01"
    return pm, nm


def month_label(month):
    names = ["", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
             "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
    try:
        return f"{names[int(month[5:7])]} {month[:4]}"
    except Exception:
        return month


def build_attendance_matrix(client, members, dates, month=None):
    """Сетка посещаемости: строки = дети, колонки = даты занятий.

    Колонки — объединение (по возрастанию):
      * дат занятий по расписанию (dates),
      * дат, на которые уже есть отметки посещаемости (a-поля в members).
    Так прошлые месяцы (где расписание пустое, но посещаемость велась) тоже
    показывают свои отметки, а будущие — пустые кликабельные колонки.

    Если передан ``month`` ('YYYY-MM'), колонки ограничиваются этим месяцем
    (поля a<YYYY>_<M>_<D> в members приходят сразу за весь учебный год —
    поэтому их нужно отфильтровать по выбранному месяцу).

    Для каждого ребёнка берём текущее значение из поля a<YYYY>_<M>_<D>
    (1 посетил, 2 нет, 3 болел).
    """
    import datetime
    year = client.year
    wd = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

    # диапазон выбранного месяца (ограничиваем колонки месячной таблицей)
    month_prefix = None
    if month:
        month_prefix = month[:7]  # 'YYYY-MM'

    # собираем даты, на которые есть отметки, из a-полей всех детей
    e_dates = set()
    for m in members:
        for k, v in m.items():
            if v is not None and k.startswith("a"):
                # формат ключа: a<YYYY>_<M>_<D> (без ведущих нулей), напр. a2026_4_25
                try:
                    parts = k[1:].split("_")
                    if len(parts) != 3:
                        continue
                    yy, mm, dd = parts
                    e_dates.add(f"{int(yy):04d}-{int(mm):02d}-{int(dd):02d}")
                except Exception:
                    continue

    def _cancelled(d):
        # день отменён, если стоит активное исключение type=cancel
        # (например, createEventGroupScheduleDate type=cancel)
        for e in d.get("exclusions") or []:
            if isinstance(e, dict) and e.get("type") == "cancel" and e.get("is_active"):
                return True
        return False

    # объединяем расписание и фактические отметки, сортируем.
    # отменённые дни из колонок исключаем — они означают «день удалён».
    all_dates = set(
        (d.get("date") or "")[:10] for d in dates
        if (d.get("date") or "")[:10] and not _cancelled(d)
    )
    all_dates |= e_dates
    if month_prefix:
        all_dates = {d for d in all_dates if d[:7] == month_prefix}

    cols = []
    for date in sorted(all_dates):
        try:
            dt = datetime.datetime.strptime(date, "%Y-%m-%d")
            weekday = wd[dt.weekday()]
            daynum = dt.day
        except Exception:
            weekday, daynum = "", ""
        key = client.attendance_field_key(date, year)
        cols.append({
            "date": date,
            "daynum": daynum,
            "weekday": weekday,
            "key": key,
            "recorded": key in e_dates,
        })

    rows = []
    for m in members:
        cells = []
        for c in cols:
            v = m.get(c["key"])
            # e-поле может вернуться как строка — нормализуем
            try:
                v = int(v) if v is not None else None
            except Exception:
                v = None
            cells.append({"date": c["date"], "key": c["key"], "value": v})
        rows.append({
            "kid_id": m.get("kid_id"),
            "name": f"{m.get('kid_last_name','')} {m.get('kid_first_name','')} {m.get('kid_patro_name','')}".strip(),
            "birthday": m.get("kid_birthday"),
            "age": m.get("kid_age"),
            "active": int(m.get("type_active", 1)) == 1,
            "type_code": m.get("type_code"),
            "reason": _plain(m.get("type_details") or ""),
            "cells": cells,
        })
    return {"cols": cols, "rows": rows}


@app.route("/group/<int:group_id>/attendance", methods=["POST"])
@login_required
@safe
def attendance_cell(group_id):
    """AJAX: проставить статус посещаемости в ячейке сетки."""
    client = get_client()
    data = request.get_json(silent=True) or {}
    date = (data.get("date") or "")
    kid_id = (data.get("kid_id") or "")
    value = data.get("value")  # true — посетил, false — нет
    if not date or not kid_id:
        return jsonify({"ok": False, "error": "не хватает параметров"}), 400
    try:
        client.save_attendance(date, group_id, kid_id, bool(value))
        return jsonify({"ok": True, "value": bool(value)})
    except NavigatorError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/group/<int:group_id>/attendance_toggle", methods=["POST"])
@login_required
@safe
def attendance_toggle(group_id):
    """AJAX: пакетная простановка посещаемости (все ученики за одну дату).

    Принимает JSON: { "date": "YYYY-MM-DD", "entries": [{"kid_id": "...", "value": 1}, ...] }
    Записывает каждую пару kid_id/value через save_attendance.
    Возвращает итоговое количество сохранённых записей.
    """
    client = get_client()
    data = request.get_json(silent=True) or {}
    date = (data.get("date") or "")
    entries = data.get("entries") or []
    if not date or not entries:
        return jsonify({"ok": False, "error": "не хватает параметров (date, entries)"}), 400
    saved = 0
    errors = []
    for e in entries:
        kid_id = (e.get("kid_id") or "")
        value = e.get("value")
        if not kid_id or value is None:
            continue
        try:
            client.save_attendance(date, group_id, kid_id, bool(value))
            saved += 1
        except NavigatorError as ex:
            errors.append(str(ex))
        except Exception as ex:
            errors.append(str(ex))
    if errors:
        return jsonify({"ok": False, "error": "; ".join(errors[:3]), "saved": saved})
    return jsonify({"ok": True, "saved": saved})


@app.route("/api/group/<int:group_id>/mark_all_present", methods=["POST"])
@login_required
@safe
def api_mark_all_present(group_id):
    """Отметить ВСЕХ обучающихся группы присутствующими за дату.

    Кнопки-галочки в блоке «Занятия» на главной (только для сегодняшнего
    дня). Детей, у которых уже стоит «посетил» (1), повторно не сохраняем —
    экономим запросы к навигатору.
    """
    client = get_client()
    data = request.get_json(silent=True) or {}
    date = (data.get("date") or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        return jsonify({"ok": False, "error": "Некорректная дата"}), 400

    members = client.get_all_members(group_id)
    key = client.attendance_field_key(date, client.year)
    already = 0
    saved = 0
    errors = []
    for m in members:
        kid_id = m.get("kid_id")
        if not kid_id:
            continue
        try:
            cur = int(m.get(key)) if m.get(key) is not None else None
        except (TypeError, ValueError):
            cur = None
        if cur == 1:
            already += 1
            continue
        try:
            client.save_attendance(date, group_id, kid_id, True)
            saved += 1
        except Exception as ex:
            errors.append(str(ex))

    total = saved + already + len(errors)
    if not total:
        return jsonify({"ok": False, "error": "В группе нет обучающихся"}), 400
    if errors:
        return jsonify({"ok": False, "error": "; ".join(errors[:3]),
                        "saved": saved, "already": already, "total": total})
    return jsonify({"ok": True, "saved": saved, "already": already, "total": total})


@app.route("/group/<int:group_id>/save_attendance", methods=["POST"])
@login_required
@safe
def save_attendance(group_id):
    client = get_client()
    date = (request.form.get("date") or "").strip()
    month = (request.form.get("month") or "").strip()
    kids = request.form.getlist("present[]")
    members = client.get_members(group_id, month or None)
    saved = 0
    errors = 0
    for m in members:
        kid_id = m.get("kid_id")
        if not kid_id:
            continue
        present = kid_id_in(kid_id, kids)
        try:
            client.save_attendance(date, group_id, kid_id, present)
            saved += 1
        except Exception:
            errors += 1
    flash(f"Посещаемость за {date} сохранена: {saved} записей"
          + (f", ошибок: {errors}" if errors else ""), "ok" if not errors else "error")
    return redirect(url_for("group_page", group_id=group_id, tab="attendance", month=month))


# ---- массовая отметка посещаемости за все дни занятий группы
_att_bulk_jobs = {}


def _att_bulk_dates(client, group_id, month):
    """Все дни занятий группы за её период (без отменённых)."""
    group = {}
    try:
        group = client.get_group(group_id) or {}
    except Exception:
        group = {}
    dates = []
    for m in _group_period_months(group, month):
        try:
            days = client.get_dates(group_id, m) or []
        except Exception:
            continue
        for d in days:
            dd = (d.get("date") or "")[:10]
            if not dd or _dash_day_cancelled(d):
                continue
            if dd not in dates:
                dates.append(dd)
    dates.sort()
    return dates


def _att_bulk_worker(job_id):
    job = _att_bulk_jobs.get(job_id)
    if not job:
        return
    client = job.get("client")
    group_id = job.get("group_id")
    for date, kid_id in job.get("pairs") or []:
        try:
            client.save_attendance(date, group_id, kid_id, True)
            job["saved"] += 1
        except Exception as ex:
            job["errors"] += 1
            job["error"] = str(ex)
        job["done"] += 1
    job["state"] = "done"
    job.pop("pairs", None)
    job.pop("client", None)


@app.route("/group/<int:group_id>/attendance_bulk_start", methods=["POST"])
@login_required
@safe
def attendance_bulk_start(group_id):
    """Фоновая отметка «все присутствовали» за все дни занятий группы."""
    client = get_client()
    month = (request.form.get("month") or request.args.get("month") or "").strip() or time_now("%Y-%m")

    dates = _att_bulk_dates(client, group_id, month)
    if not dates:
        return jsonify({"ok": False, "error": "В расписании группы нет дней занятий"}), 400

    members = []
    for m in client.get_all_members(group_id) or []:
        try:
            active = int(m.get("type_active", 1)) == 1
        except (TypeError, ValueError):
            active = True
        if active and m.get("kid_id"):
            members.append(m)
    if not members:
        return jsonify({"ok": False, "error": "В группе нет активных обучающихся"}), 400

    pairs = []
    for date in dates:
        key = client.attendance_field_key(date, client.year)
        for m in members:
            try:
                already = int(m.get(key)) == 1 if m.get(key) is not None else False
            except (TypeError, ValueError):
                already = False
            if not already:
                pairs.append((date, m.get("kid_id")))

    if not pairs:
        return jsonify({"ok": True, "job": None, "total": 0})

    now = time.time()
    for k in [k for k, v in _att_bulk_jobs.items()
              if v.get("state") == "done" and now - v.get("ts", now) > 900]:
        _att_bulk_jobs.pop(k, None)

    job_id = os.urandom(8).hex()
    _att_bulk_jobs[job_id] = {
        "client": client,
        "group_id": group_id,
        "pairs": pairs,
        "total": len(pairs),
        "done": 0,
        "saved": 0,
        "errors": 0,
        "error": "",
        "state": "running",
        "ts": now,
    }
    threading.Thread(target=_att_bulk_worker, args=(job_id,), daemon=True).start()
    return jsonify({
        "ok": True,
        "job": job_id,
        "total": len(pairs),
        "dates": len(dates),
        "kids": len(members),
    })


@app.route("/group/<int:group_id>/attendance_bulk_status")
@login_required
@safe
def attendance_bulk_status(group_id):
    job = _att_bulk_jobs.get((request.args.get("job") or "").strip())
    if not job:
        return jsonify({"ok": False, "error": "Задача не найдена"}), 404
    return jsonify({
        "ok": True,
        "state": job["state"],
        "total": job["total"],
        "done": job["done"],
        "saved": job["saved"],
        "errors": job["errors"],
        "error": (job.get("error") or "")[:300],
    })


def kid_id_in(kid_id, kids):
    return any(k == kid_id or k == str(kid_id) for k in kids)


@app.route("/group/<int:group_id>/save_lesson", methods=["POST"])
@login_required
@safe
def save_lesson(group_id):
    client = get_client()
    date = (request.form.get("lesson_date") or "").strip()
    theme = (request.form.get("theme") or "").strip()
    desc = (request.form.get("description") or "").strip()
    types = request.form.getlist("types")
    if not date or not theme:
        flash("Укажите дату и тему занятия", "error")
        return redirect(url_for("group_page", group_id=group_id, tab="ktp"))
    # Навигатор ищет занятие по точному времени из расписания
    if re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        try:
            for l in client.get_lessons(group_id, date[:7]) or []:
                ld = _ktp_parse_dt(l.get("date"))
                if ld and ld.strftime("%Y-%m-%d") == date:
                    date = ld.strftime("%Y-%m-%d %H:%M:%S")
                    break
        except Exception:
            pass
    try:
        client.save_lesson(date, group_id, theme, types, desc)
        flash("Занятие (КТП) сохранено", "ok")
    except Exception as e:
        flash(str(e), "error")
    return redirect(url_for("group_page", group_id=group_id, tab="ktp"))


# ------------------------------------------------------------------ КТП через Excel
KTP_DEFAULT_TYPES = [
    {"id": "1121", "name": "Учебное занятие"},
    {"id": "247", "name": "Практическая работа"},
    {"id": "3022", "name": "Дистанционное занятие"},
]


def _ktp_norm_name(value):
    """Нормализация названия типа: регистр и лишние пробелы не важны."""
    return re.sub(r"\s+", " ", str(value or "").strip()).lower()


def _ktp_type_rank(name):
    """Порядок в выпадающем списке: учебное → практическое → дистанционное."""
    n = _ktp_norm_name(name)
    if "учебн" in n:
        return 0
    if "практ" in n:
        return 1
    if "дистанц" in n:
        return 2
    return 3


def _ktp_types_from_lessons(lessons):
    """Уникальные типы занятий из записей КТП (id + название)."""
    counts = {}
    for l in lessons or []:
        for t in l.get("types") or []:
            if not isinstance(t, dict) or not t.get("id"):
                continue
            name = re.sub(r"\s+", " ", str(t.get("name") or "").strip())
            key = (str(t["id"]), name)
            counts[key] = counts.get(key, 0) + 1
    out = [{"id": k[0], "name": k[1] or k[0]} for k in counts]
    out.sort(key=lambda t: (_ktp_type_rank(t["name"]), _ktp_norm_name(t["name"]), t["id"]))
    return out


def _ktp_complete_types(types):
    """Дополняет список стандартными категориями (учебное/практика/дистант)."""
    out = [dict(t) for t in types]
    ranks = {_ktp_type_rank(t["name"]) for t in out}
    for d in KTP_DEFAULT_TYPES:
        r = _ktp_type_rank(d["name"])
        if r not in ranks:
            out.append(dict(d))
            ranks.add(r)
    out.sort(key=lambda t: (_ktp_type_rank(t["name"]), _ktp_norm_name(t["name"]), t["id"]))
    return out


def _ktp_type_options(client, group_id, lessons, month):
    """Типы для выпадающего списка шаблона.

    Берём реальные типы, которые группа уже использовала в КТП (их id и
    названия отдаёт сам Навигатор). Если в текущем периоде КТП ещё пустое —
    смотрим прошлый учебный год. Затем добиваем стандартными категориями,
    чтобы всегда были доступны учебное / практическое / дистанционное.
    """
    types = _ktp_types_from_lessons(lessons)
    if not types:
        try:
            prev = f"{int(month[:4]) - 1:04d}-{month[5:7]}"
        except Exception:
            prev = None
        if prev:
            extra = []
            for m in _academic_year_months(prev):
                try:
                    extra.extend(client.get_lessons(group_id, m) or [])
                except Exception:
                    continue
            types = _ktp_types_from_lessons(extra)
    return _ktp_complete_types(types)


def _ktp_resolve_lesson_dt(client, group_id, dt, cache):
    """Точная дата-время занятия для сохранения КТП.

    Навигатор ищет занятие по времени из расписания, поэтому ``00:00:00``
    даёт ошибку «Нет занятий на указанное время». Если в файле есть время —
    берём его, если только дата (старые файлы) — подставляем время занятия
    на этот день из расписания.
    """
    if dt.hour or dt.minute or dt.second:
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    month = dt.strftime("%Y-%m")
    if month not in cache:
        try:
            cache[month] = client.get_lessons(group_id, month) or []
        except Exception:
            cache[month] = []
    day = dt.strftime("%Y-%m-%d")
    for l in cache[month]:
        ld = _ktp_parse_dt(l.get("date"))
        if ld and ld.strftime("%Y-%m-%d") == day:
            return ld.strftime("%Y-%m-%d %H:%M:%S")
    return day


def _ktp_types(client, group_id):
    """Стандартные типы (для импорта, если в файле нет скрытого листа types)."""
    return [dict(t) for t in KTP_DEFAULT_TYPES]


def _ktp_type_name(value):
    """Название типа из поля ``types`` занятия (список dict/строк или строка)."""
    if not value:
        return ""
    first = value[0] if isinstance(value, (list, tuple)) and value else value
    if isinstance(first, dict):
        return str(first.get("name") or first.get("title") or first.get("id") or "")
    return str(first)


def _ktp_type_id(value):
    """ID типа из поля ``types`` занятия."""
    if not value:
        return ""
    first = value[0] if isinstance(value, (list, tuple)) and value else value
    if isinstance(first, dict):
        return str(first.get("id") or "")
    return str(first)


def _ktp_parse_dt(value):
    """Дата/время из ячейки Excel или строки API."""
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, datetime.date):
        return datetime.datetime(value.year, value.month, value.day)
    if isinstance(value, (int, float)):
        try:
            return datetime.datetime(1899, 12, 30) + datetime.timedelta(days=float(value))
        except Exception:
            return None
    s = str(value or "").strip()
    if not s:
        return None
    for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _academic_year_months(ref_month):
    """12 месяцев учебного года (сентябрь → август) вокруг месяца ``ref_month``."""
    try:
        y, m = int(ref_month[:4]), int(ref_month[5:7])
    except Exception:
        today = time_now("%Y-%m")
        y, m = int(today[:4]), int(today[5:7])
    start_y = y if m >= 9 else y - 1
    months = []
    for i in range(12):
        mm = 9 + i
        months.append(f"{start_y + (mm - 1) // 12:04d}-{(mm - 1) % 12 + 1:02d}")
    return months


def _group_period_months(group, fallback_month):
    """Месяцы от начала до конца периода группы (включительно).

    Это «всё время» жизни группы: именно на этот период у неё есть занятия.
    Если даты периода не пришли — откатываемся к учебному году.
    """
    ds = _ktp_parse_dt(group.get("date_start")) if isinstance(group, dict) else None
    de = _ktp_parse_dt(group.get("date_end")) if isinstance(group, dict) else None
    if ds and de and ds <= de:
        months = []
        y, m = ds.year, ds.month
        end = (de.year, de.month)
        guard = 0
        while (y, m) <= end and guard < 120:
            months.append(f"{y:04d}-{m:02d}")
            m += 1
            if m > 12:
                m = 1
                y += 1
            guard += 1
        if months:
            return months
    return _academic_year_months(fallback_month)


def _ktp_fill_weekday_cache(data, weekdays):
    """Проставляет кэшированные значения для формул =WEEKDAY(...).

    openpyxl сохраняет формулу без значения, и часть просмотрщиков (например,
    LibreOffice с отключённым пересчётом) показывает пустую ячейку. В исходном
    файле кэш был — добавляем его, чтобы день недели был виден сразу.
    Если структура файла не совпадёт, тихо возвращаем исходные байты.
    """
    import zipfile
    try:
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as zin, \
                zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                payload = zin.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    text = payload.decode("utf-8")

                    def repl(m):
                        val = weekdays.get(int(m.group(2)))
                        if val is None:
                            return m.group(0)
                        return m.group(1) + f"<v>{val}</v>" + m.group(3)

                    text = re.sub(
                        r'(<c r="A(\d+)"[^>]*><f>WEEKDAY\(B\2,1\)</f>)<v\s*/?>(?:</v>)?(</c>)',
                        repl, text,
                    )
                    payload = text.encode("utf-8")
                zout.writestr(item, payload)
        return out.getvalue()
    except Exception:
        return data


@app.route("/group/<int:group_id>/ktp_template.xlsx")
@login_required
@safe
def ktp_template(group_id):
    """Скачать Excel-шаблон КТП: дата/время, тип (выпадающий список), тема, описание."""
    client = get_client()
    month = (request.args.get("month") or "").strip() or time_now("%Y-%m")
    if not re.match(r"^\d{4}-\d{2}$", month):
        month = time_now("%Y-%m")
    scope = (request.args.get("scope") or "all").strip().lower()

    if not _OPENPYXL_OK:
        flash("Для Excel-шаблона на сервере не установлен openpyxl", "error")
        return redirect(url_for("group_page", group_id=group_id, tab="ktp", month=month))

    if scope == "month":
        months = [month]
    else:
        # по умолчанию — все занятия группы за весь период её жизни
        group = {}
        try:
            group = client.get_group(group_id) or {}
        except Exception:
            group = {}
        months = _group_period_months(group, month)
        if month not in months:
            months = sorted(set(months) | {month})

    lessons = []
    for m in months:
        try:
            lessons.extend(client.get_lessons(group_id, m) or [])
        except Exception:
            continue
    lessons.sort(key=lambda l: (l.get("date") or ""))
    # на всякий случай убираем дубли по дате/времени
    seen_dates = set()
    uniq = []
    for l in lessons:
        key = (l.get("date") or "")[:19]
        if not key or key in seen_dates:
            continue
        seen_dates.add(key)
        uniq.append(l)
    lessons = uniq

    types = _ktp_type_options(client, group_id, lessons, month)
    default_name = types[0]["name"] if types else ""
    known = {_ktp_norm_name(t["name"]): t for t in types}

    rows = []
    for l in lessons:
        dt = _ktp_parse_dt(l.get("date"))
        if not dt:
            continue
        tname = re.sub(r"\s+", " ", _ktp_type_name(l.get("types")).strip())
        if tname and _ktp_norm_name(tname) not in known:
            t = {"id": _ktp_type_id(l.get("types")), "name": tname}
            types.append(t)
            known[_ktp_norm_name(tname)] = t
        rows.append((dt, tname or default_name, l.get("theme") or "", l.get("description") or ""))

    wb = Workbook()
    ws = wb.active
    ws.title = "Лист1"

    header = ["День недели", "Дата", "Тема", "Тип", "Описание"]
    ws.append(header)
    head_font = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="E8EDFF")
    for c in ws[1]:
        c.font = head_font
        c.fill = head_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    wd_by_row = {}
    for i, (dt, tname, theme, desc) in enumerate(rows, start=2):
        weekday_cell = ws.cell(row=i, column=1, value=f"=WEEKDAY(B{i},1)")
        weekday_cell.number_format = "dddd"   # как в оригинале: «вторник», а не 2
        weekday_cell.alignment = Alignment(horizontal="center")
        # Excel WEEKDAY(...,1): Вс=1 … Сб=7 (для кэша значения)
        wd_by_row[i] = (dt.isoweekday() % 7) + 1
        date_cell = ws.cell(row=i, column=2, value=dt)
        date_cell.number_format = "DD.MM.YYYY HH:MM"
        ws.cell(row=i, column=3, value=theme or None).alignment = Alignment(wrap_text=True, vertical="top")
        ws.cell(row=i, column=4, value=tname or None).alignment = Alignment(vertical="top")
        ws.cell(row=i, column=5, value=desc or None).alignment = Alignment(wrap_text=True, vertical="top")

    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 18
    ws.column_dimensions["C"].width = 55
    ws.column_dimensions["D"].width = 24
    ws.column_dimensions["E"].width = 90
    ws.freeze_panes = "A2"

    # скрытый лист с парами «название — id»: нужен для выпадающего списка
    # и для обратного сопоставления при загрузке файла
    ws_types = wb.create_sheet("types")
    ws_types.append(["name", "id"])
    for t in types:
        ws_types.append([t["name"], t["id"]])
    ws_types.column_dimensions["A"].width = 30
    ws_types.sheet_state = "hidden"

    if types and rows:
        last = len(types) + 1
        dv = DataValidation(
            type="list",
            formula1=f"types!$A$2:$A${last}",
            allow_blank=False,
            showErrorMessage=True,
            showInputMessage=True,
        )
        dv.errorTitle = "Тип занятия"
        dv.error = "Выберите тип из выпадающего списка"
        dv.promptTitle = "Тип занятия"
        dv.prompt = "Выберите тип из списка"
        ws.add_data_validation(dv)
        dv.add(f"D2:D{len(rows) + 1}")

    bio = io.BytesIO()
    wb.save(bio)
    data = _ktp_fill_weekday_cache(bio.getvalue(), wd_by_row)
    suffix = month if scope == "month" else "all"
    fname = f"ktp_{group_id}_{suffix}.xlsx"
    return send_file(
        io.BytesIO(data),
        as_attachment=True,
        download_name=fname,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/group/<int:group_id>/ktp_import", methods=["POST"])
@login_required
@safe
def ktp_import(group_id):
    """Заполнить КТП по Excel-файлу (темы, типы, описания)."""
    client = get_client()
    month = (request.form.get("month") or "").strip() or time_now("%Y-%m")
    back = url_for("group_page", group_id=group_id, tab="ktp", month=month)

    if not _OPENPYXL_OK:
        flash("Для загрузки КТП на сервере не установлен openpyxl", "error")
        return redirect(back)

    f = request.files.get("file")
    if not f or not (f.filename or "").strip():
        flash("Выберите файл Excel (.xlsx)", "error")
        return redirect(back)
    if not f.filename.lower().endswith((".xlsx", ".xlsm")):
        flash("Нужен файл Excel формата .xlsx", "error")
        return redirect(back)

    try:
        wb = load_workbook(f, read_only=True, data_only=False)
    except Exception as ex:
        flash(f"Не удалось прочитать файл: {ex}", "error")
        return redirect(back)

    # соответствие «название типа → id»: из скрытого листа файла, затем стандартные
    name_to_id = {}
    if "types" in wb.sheetnames:
        try:
            for row in wb["types"].iter_rows(min_row=2, values_only=True):
                if row and row[0] and row[1] is not None:
                    name_to_id[_ktp_norm_name(row[0])] = str(row[1]).strip()
        except Exception:
            pass
    types = _ktp_types(client, group_id)
    for t in types:
        name_to_id.setdefault(_ktp_norm_name(t["name"]), t["id"])
    default_id = types[0]["id"] if types else "1121"

    ws = wb.active
    saved = 0
    skipped = 0
    errors = []
    first_month = None
    lessons_cache = {}

    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row:
            continue
        date_val = row[1] if len(row) > 1 else None
        theme_val = row[2] if len(row) > 2 else None
        type_val = row[3] if len(row) > 3 else None
        desc_val = row[4] if len(row) > 4 else None

        theme = str(theme_val).strip() if theme_val is not None else ""
        if date_val in (None, "") and not theme:
            continue
        if date_val in (None, ""):
            errors.append("строка без даты")
            continue
        dt = _ktp_parse_dt(date_val)
        if not dt:
            errors.append(f"неверная дата: {date_val!r}")
            continue
        if not theme:
            skipped += 1
            continue

        type_id = ""
        if type_val is None or str(type_val).strip() == "":
            type_id = default_id
        elif isinstance(type_val, (int, float)) and not isinstance(type_val, bool):
            type_id = str(int(type_val))
        else:
            sval = str(type_val).strip()
            if sval.isdigit():
                type_id = sval
            else:
                type_id = name_to_id.get(_ktp_norm_name(sval)) or default_id

        date_str = dt.strftime("%Y-%m-%d")
        date_value = _ktp_resolve_lesson_dt(client, group_id, dt, lessons_cache)
        desc = str(desc_val).strip() if desc_val is not None else ""
        try:
            client.save_lesson(date_value, group_id, theme, [type_id], desc)
            saved += 1
            if first_month is None:
                first_month = date_str[:7]
        except Exception as ex:
            errors.append(f"{date_str}: {ex}")

    if saved or skipped or errors:
        msg = f"КТП загружено: сохранено {saved}"
        if skipped:
            msg += f", пропущено без темы {skipped}"
        if errors:
            msg += f", ошибок {len(errors)}"
            msg += ". " + "; ".join(errors[:3])
        flash(msg, "ok" if not errors else "error")
    else:
        flash("В файле не найдено занятий с датой и темой", "error")

    return redirect(url_for("group_page", group_id=group_id, tab="ktp",
                            month=first_month or month))


def _ktp_collect_lessons(client, group_id, ref_month):
    """Все занятия группы за её период, по порядку дат (без дублей)."""
    group = {}
    try:
        group = client.get_group(group_id) or {}
    except Exception:
        group = {}
    lessons = []
    for m in _group_period_months(group, ref_month):
        try:
            lessons.extend(client.get_lessons(group_id, m) or [])
        except Exception:
            continue
    lessons = [l for l in lessons if _ktp_parse_dt(l.get("date"))]
    lessons.sort(key=lambda l: (l.get("date") or ""))
    seen = set()
    out = []
    for l in lessons:
        key = (l.get("date") or "")[:19]
        if key in seen:
            continue
        seen.add(key)
        out.append(l)
    return out


@app.route("/group/<int:group_id>/ktp_copy_from", methods=["POST"])
@login_required
@safe
def ktp_copy_from(group_id):
    """Перенести КТП из другой группы той же программы по порядку занятий.

    Темы, типы и описания берутся из 1-го, 2-го… занятия источника и
    записываются в 1-е, 2-е… занятие текущей группы (дни могут отличаться).
    """
    client = get_client()
    month = (request.form.get("month") or "").strip() or time_now("%Y-%m")
    back = url_for("group_page", group_id=group_id, tab="ktp", month=month)

    try:
        source_id = int(request.form.get("source_id") or 0)
    except (TypeError, ValueError):
        source_id = 0
    if not source_id or source_id == group_id:
        flash("Выберите группу-источник", "error")
        return redirect(back)

    group = client.get_group(group_id) or {}
    event_id = str(group.get("event_id"))
    allowed = {}
    for g in client.get_groups() or []:
        if str(g.get("event_id")) == event_id:
            allowed[str(g.get("id"))] = g.get("name") or str(g.get("id"))
    if str(source_id) not in allowed or str(source_id) == str(group_id):
        flash("Группа-источник должна быть из той же программы", "error")
        return redirect(back)

    src = _ktp_collect_lessons(client, source_id, month)
    dst = _ktp_collect_lessons(client, group_id, month)
    if not src or not dst:
        flash("Не найдены занятия для переноса", "error")
        return redirect(back)

    copied = 0
    skipped = 0
    errors = []
    first_month = None
    for s, d in zip(src, dst):
        theme = (s.get("theme") or "").strip()
        if not theme:
            skipped += 1
            continue
        types = [str(t.get("id")) for t in (s.get("types") or [])
                 if isinstance(t, dict) and t.get("id")]
        if not types:
            types = [KTP_DEFAULT_TYPES[0]["id"]]
        desc = s.get("description") or ""
        date_value = (d.get("date") or "")[:19]
        try:
            client.save_lesson(date_value, group_id, theme, types, desc)
            copied += 1
            if first_month is None:
                first_month = date_value[:7]
        except Exception as ex:
            errors.append(f"{date_value[:10]}: {ex}")

    msg = f"КТП перенесено из «{allowed[str(source_id)]}»: {copied} занятий"
    if len(src) != len(dst):
        msg += f" (в группах разное число занятий: {len(src)} и {len(dst)})"
    if skipped:
        msg += f", пропущено без темы {skipped}"
    if errors:
        msg += f", ошибок {len(errors)}. " + "; ".join(errors[:3])
    flash(msg, "ok" if not errors else "error")
    return redirect(url_for("group_page", group_id=group_id, tab="ktp",
                            month=first_month or month))


# ------------------------------------------------------------------ диагностика (Word)
DIAG_CRITERIA = [
    ["Уровень знаний и умений", "Низкий уровень", "Средний уровень", "Высокий уровень"],
    ["Теоретические знания", "Определяются по результатам собеседования", "", ""],
    ["Практические умения и навыки",
     "Ребенок не смог выполнить задание без помощи педагога или работал самостоятельно, но задание выполнено не верно",
     "Задание выполнено хорошо, но ребенок задавал вопросы в процессе выполнения",
     "Задание выполнено самостоятельно, быстро и качественно"],
    ["Личностные качества",
     "Определяются в результате педагогического наблюдения в процессе выполнения задания", "", ""],
]


def _docx_cell_border(cell):
    """Рамка ячейки (как в старом pomoika.py)."""
    tc_pr = cell._element.get_or_add_tcPr()
    for name in ("top", "left", "bottom", "right"):
        border = tc_pr.find(qn(f"w:{name}"))
        if border is None:
            border = OxmlElement(f"w:{name}")
            tc_pr.append(border)
        border.set(qn("w:val"), "single")
        border.set(qn("w:sz"), "4")
        border.set(qn("w:space"), "0")
        border.set(qn("w:color"), "000000")


def _docx_add_table(doc, data, widths=None):
    """Таблица с рамками; widths — ширины колонок в дюймах."""
    table = doc.add_table(rows=len(data), cols=len(data[0]))
    try:
        table.autofit = False
    except Exception:
        pass
    for i, row in enumerate(data):
        for j, value in enumerate(row):
            cell = table.cell(i, j)
            cell.text = "" if value is None else str(value)
            _docx_cell_border(cell)
    for idx, col in enumerate(table.columns):
        if widths and idx < len(widths):
            width = Inches(widths[idx])
        else:
            max_length = max((len(c.text) for c in col.cells), default=1) or 1
            width = Inches(0.15 * max_length)
        for cell in col.cells:
            cell.width = width
            for p in cell.paragraphs:
                p.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.CENTER
    return table


def _docx_merge(table, r1, c1, r2, c2):
    """Объединяет ячейки, сохраняя непустое содержимое."""
    content = None
    for r in range(r1, r2 + 1):
        for c in range(c1, c2 + 1):
            text = table.cell(r, c).text.strip()
            if text:
                content = text
    cell = table.cell(r1, c1)
    cell.merge(table.cell(r2, c2))
    if content:
        cell.text = content


def _docx_paragraph(doc, parts, font_size=14, alignment=None):
    p = doc.add_paragraph()
    for text, bold in parts:
        run = p.add_run(text)
        run.bold = bold
        run.font.size = Pt(font_size)
    if alignment == "center":
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    elif alignment == "justify":
        p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    return p


def _fio(m):
    return " ".join(
        str(x) for x in (m.get("kid_last_name"), m.get("kid_first_name"), m.get("kid_patro_name"))
        if x
    ).strip()


@app.route("/group/<int:group_id>/diagnostics.docx")
@login_required
@safe
def group_diagnostics(group_id):
    """Скачать Word с диагностикой группы (входная/выходная).

    Повторяет старый pomoika.py: таблица «№ / ФИО / уровень знаний»
    (низкий-средний-высокий), итоги и страница с критериями оценки.
    """
    client = get_client()
    kind = (request.args.get("kind") or "in").strip().lower()
    if kind not in ("in", "out"):
        kind = "in"

    if not _DOCX_OK:
        flash("Для диагностики на сервере не установлен python-docx", "error")
        return redirect(url_for("group_page", group_id=group_id))

    group = client.get_group(group_id) or {}
    program = ""
    try:
        for g in client.get_groups() or []:
            if str(g.get("id")) == str(group_id):
                program = g.get("program_name") or ""
                break
    except Exception:
        pass
    if not program and group.get("event_id"):
        try:
            program = (client.get_program(group.get("event_id")) or {}).get("name") or ""
        except Exception:
            program = ""

    members = []
    for m in client.get_all_members(group_id) or []:
        try:
            active = int(m.get("type_active", 1)) == 1
        except (TypeError, ValueError):
            active = True
        if active:
            members.append(m)

    if not members:
        flash("В группе нет активных обучающихся", "error")
        return redirect(url_for("group_page", group_id=group_id))

    rows = []
    low = middle = high = 0
    for i, m in enumerate(members, start=1):
        r = random.randint(0, 100)
        if kind == "out":
            level = "high" if r >= 70 else "middle"
        else:
            level = "middle" if r >= 70 else "low"
        row = [i, _fio(m), "", "", ""]
        if level == "low":
            row[2] = "+"
            low += 1
        elif level == "middle":
            row[3] = "+"
            middle += 1
        else:
            row[4] = "+"
            high += 1
        rows.append(row)

    doc = DocxDocument()
    title_kind = "Выходная" if kind == "out" else "Входная"
    title = re.sub(r"\s+", " ", f"{title_kind} диагностика {program} {group.get('name') or ''}").strip()
    _docx_paragraph(doc, [(title, True)], 14, "center")

    table = _docx_add_table(
        doc,
        [["#п/п", "ФИО обучающегося", "уровень знаний", "", ""],
         ["", "", "низкий", "средний", "высокий"]] + rows,
        widths=[0.55, 3.2, 1.05, 1.05, 1.05],
    )
    _docx_merge(table, 0, 0, 1, 0)
    _docx_merge(table, 0, 1, 1, 1)
    _docx_merge(table, 0, 2, 0, 4)

    _docx_paragraph(doc, [(f"Итого: {low} низкий, {middle} средний, {high} высокий", False)], 14, "center")

    doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    _docx_paragraph(doc, [("Критерии оценки", True)], 14, "center")
    criteria = _docx_add_table(doc, DIAG_CRITERIA, widths=[1.75, 1.65, 1.65, 1.65])
    _docx_merge(criteria, 1, 1, 1, 3)
    _docx_merge(criteria, 3, 1, 3, 3)

    _docx_paragraph(
        doc,
        [("Форма определения уровня освоения программы:", True),
         (" педагогическое наблюдение, собеседование, анализ практической работы, результат проекта.", False)],
        14, "justify",
    )

    bio = io.BytesIO()
    doc.save(bio)
    bio.seek(0)
    fname = re.sub(r'[\\/:*?"<>|]+', "", f"{title_kind} диагностика {program} {group.get('name') or ''}.docx")
    fname = re.sub(r"\s+", " ", fname).strip()
    return send_file(
        bio,
        as_attachment=True,
        download_name=fname,
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


@app.route("/group/<int:group_id>/add_day", methods=["POST"])
@login_required
@safe
def add_day(group_id):
    """Добавить день (занятие) в расписание посещаемости группы.

    Тело JSON: {date: 'YYYY-MM-DD HH:MM:SS', periods:
    [{time_start, duration, duration_length, breaks}]}. Работает от имени
    текущего пользователя (его права на группу проверяет навигатор).
    """
    client = get_client()
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    payload = data.get("data") or data
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Некорректный payload"}), 400
    date = (payload.get("date") or "").strip()
    if not date:
        return jsonify({"ok": False, "error": "Укажите дату"}), 400
    periods = []
    for p in (payload.get("periods") or []) or []:
        if not isinstance(p, dict):
            continue
        time_start = (p.get("time_start") or "").strip()
        if not time_start:
            continue
        try:
            duration = float(p.get("duration") or 1)
        except (TypeError, ValueError):
            duration = 1
        if float(duration) == int(duration):
            duration = int(duration)
        try:
            duration_length = int(p.get("duration_length") or 45)
        except (TypeError, ValueError):
            duration_length = 45
        breaks = []
        for b_ in (p.get("breaks") or []) or []:
            try:
                breaks.append(int(b_))
            except (TypeError, ValueError):
                continue
        periods.append({"time_start": time_start, "duration": duration,
                        "duration_length": duration_length, "breaks": breaks})
    if not periods:
        return jsonify({"ok": False, "error": "Укажите хотя бы одно время занятия"}), 400
    try:
        client.add_schedule_date(group_id, date, periods)
        return jsonify({"ok": True})
    except NavigatorError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/group/<int:group_id>/cancel_day", methods=["POST"])
@login_required
@safe
def cancel_day(group_id):
    """Отменить (удалить) день из расписания посещаемости группы.

    Тело JSON: {date: 'YYYY-MM-DD HH:MM:SS'}. Работает от имени текущего
    пользователя (его права на группу проверяет навигатор).
    """
    client = get_client()
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    payload = data.get("data") or data
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "Некорректный payload"}), 400
    date = (payload.get("date") or "").strip()
    if not date:
        return jsonify({"ok": False, "error": "Укажите дату"}), 400
    try:
        client.cancel_schedule_date(group_id, date)
        return jsonify({"ok": True})
    except NavigatorError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


# ---------------------------------------------------- календарь «Задать дни»
def _sched_day10(value):
    """Первые 10 символов даты ('YYYY-MM-DD') или пустая строка."""
    return (value or "")[:10]


def _sched_active(row):
    """Активен ли день расписания (с учётом исключений add/cancel).

    ``/api/attendance/dates/get`` возвращает строку и для отменённых дней —
    активный cancel лежит в ``exclusions``. День считается «есть», если нет
    активной отмены и (задано время занятия либо есть активное добавление).
    """
    ex = row.get("exclusions") or []
    if any(e.get("is_active") and e.get("type") == "cancel" for e in ex):
        return False
    if row.get("times"):
        return True
    return any(e.get("is_active") and e.get("type") == "add" for e in ex)


def _schedule_range(schedule, year):
    """Период календаря: из расписания (period_from/to), иначе учебный год."""
    froms = [_sched_day10(s.get("period_from")) for s in (schedule or []) if _sched_day10(s.get("period_from"))]
    tos = [_sched_day10(s.get("period_to")) for s in (schedule or []) if _sched_day10(s.get("period_to"))]
    if froms and tos:
        return min(froms), max(tos)
    return f"{int(year):04d}-09-01", f"{int(year) + 1:04d}-08-31"


def _schedule_defaults(schedule):
    """Шаблон занятия по умолчанию из расписания (КТП) группы.

    by_weekday — период на каждый день недели (1=Пн..7=Вс), generic — общий.
    """
    by_wd = {}
    for s in (schedule or []):
        ts = (s.get("time_start") or "")
        tm = ts[11:16] if len(ts) >= 16 else (ts[:5] if len(ts) >= 5 else "")
        breaks = []
        for b in (s.get("breaks") or []):
            try:
                breaks.append(int(b))
            except (TypeError, ValueError):
                continue
        period = {
            "time_start": tm or "14:00",
            "duration": _norm_duration(s.get("duration")),
            "duration_length": _norm_int(s.get("duration_length"), 45),
            "breaks": breaks,
        }
        for wd in (s.get("week_days") or []):
            try:
                by_wd[int(wd)] = period
            except (TypeError, ValueError):
                continue
    generic = next(iter(by_wd.values()),
                   {"time_start": "14:00", "duration": 2, "duration_length": 45, "breaks": []})
    return {"by_weekday": by_wd, "generic": generic, "has_schedule": bool(schedule)}


def _norm_duration(value, default=2):
    """Длительность в акад. занятиях — число (int, если целое), как ждёт API."""
    try:
        d = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        d = float(default)
    return int(d) if d == int(d) else d


def _norm_int(value, default=45):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _periods_for_date(date_str, defaults):
    """Периоды занятия для даты: время берём по дню недели из расписания группы."""
    by_wd = defaults.get("by_weekday") or {}
    try:
        wd = datetime.date.fromisoformat(date_str).isoweekday()
    except Exception:
        wd = None
    period = (by_wd.get(wd) or defaults.get("generic")
              or {"time_start": "14:00", "duration": 2, "duration_length": 45, "breaks": []})
    return [dict(period)]


def _schedule_source(client, group_id, group):
    """Расписание группы: текущий год, иначе прошлый. Возвращает (schedule, from_prev)."""
    schedule = (group.get("schedule") or []) if isinstance(group, dict) else []
    if schedule:
        return schedule, False
    try:
        prev_schedule = client.get_group_schedule(group_id, str(int(client.year) - 1)) or []
    except Exception:
        prev_schedule = []
    return prev_schedule, True


@app.route("/group/<int:group_id>/schedule/days")
@login_required
@safe
def schedule_days_get(group_id):
    """Дни расписания группы для календаря «Задать дни» + шаблон занятия."""
    client = get_client()
    group = client.get_group(group_id)
    schedule, prev_used = _schedule_source(client, group_id, group)
    rng_from, rng_to = _schedule_range(schedule, client.year)
    try:
        rows = client.get_dates_range(group_id, rng_from, rng_to)
    except Exception:
        rows = []
    days = sorted({_sched_day10(d.get("date")) for d in rows
                   if _sched_day10(d.get("date")) and _sched_active(d)})
    return jsonify({
        "ok": True,
        "range": {"from": rng_from, "to": rng_to},
        "days": days,
        "defaults": _schedule_defaults(schedule),
        "year": client.year,
        "from_prev_year": prev_used,
    })


@app.route("/group/<int:group_id>/schedule/days", methods=["POST"])
@login_required
@safe
def schedule_days_set(group_id):
    """Сохранить набор дней расписания (добавить недостающие, убрать лишние)."""
    client = get_client()
    data = request.get_json(silent=True) or {}
    payload = data.get("data") or data
    wanted_set = set()
    for d in (payload.get("days") or []):
        ds = str(d)[:10]
        if re.match(r"^\d{4}-\d{2}-\d{2}$", ds):
            wanted_set.add(ds)

    group = client.get_group(group_id)
    schedule, _ = _schedule_source(client, group_id, group)
    defaults = _schedule_defaults(schedule)
    rng_from, rng_to = _schedule_range(schedule, client.year)
    try:
        rows = client.get_dates_range(group_id, rng_from, rng_to)
    except Exception:
        rows = []
    existing = {_sched_day10(d.get("date")) for d in rows
                if _sched_day10(d.get("date")) and _sched_active(d)}

    to_add = sorted(wanted_set - existing)
    to_remove = sorted(existing - wanted_set)

    added = removed = 0
    errors = []
    for ds in to_add:
        try:
            client.add_schedule_date(group_id, ds + " 00:00:00", _periods_for_date(ds, defaults))
            added += 1
        except Exception as e:
            errors.append(f"{ds}: {e}")
    for ds in to_remove:
        try:
            client.cancel_schedule_date(group_id, ds + " 00:00:00")
            removed += 1
        except Exception as e:
            errors.append(f"{ds}: {e}")

    return jsonify({"ok": not errors, "added": added, "removed": removed, "errors": errors[:20]})


@app.route("/group/<int:group_id>/accept", methods=["POST"])
@login_required
@safe
def accept_order(group_id):
    """Принять конкретную заявку на обучение."""
    client = get_client()
    order_id = request.form.get("order_id")
    date_signing = (request.form.get("date_signing") or "").strip()
    date_start = (request.form.get("date_start") or "").strip()
    decree_number = (request.form.get("decree_number") or "").strip()
    if not order_id:
        flash("Не указана заявка", "error")
        return redirect(url_for("group_page", group_id=group_id))
    if not (date_signing and date_start and decree_number):
        flash("Нужны дата приказа, дата начала и номер приказа", "error")
        return redirect(url_for("group_page", group_id=group_id))
    try:
        client.accept_to_study(order_id, date_signing, date_start, decree_number)
        flash("Заявка принята на обучение", "ok")
    except Exception as e:
        flash(str(e), "error")
    return redirect(url_for("group_page", group_id=group_id))


@app.route("/group/<int:group_id>/schedule/create", methods=["POST"])
@login_required
def schedule_create(group_id):
    """Создание расписания группы (реально отправляет запрос после подтверждения в UI)."""
    client = get_client()
    try:
        data = (request.get_json(silent=True) or {}).get("data") or {}
        client.create_group_schedule(group_id, data)
        return {"ok": True}
    except NavigatorError as e:
        return {"ok": False, "error": str(e)}, 400
    except Exception as e:
        return {"ok": False, "error": str(e)}, 400


@app.route("/group/<int:group_id>/schedule/<int:schedule_id>/update", methods=["POST"])
@login_required
def schedule_update(group_id, schedule_id):
    """Обновление расписания группы (реально отправляет запрос после подтверждения в UI)."""
    client = get_client()
    try:
        data = (request.get_json(silent=True) or {}).get("data") or {}
        client.update_group_schedule(schedule_id, group_id, data)
        return {"ok": True}
    except NavigatorError as e:
        return {"ok": False, "error": str(e)}, 400
    except Exception as e:
        return {"ok": False, "error": str(e)}, 400


@app.route("/group/<int:group_id>/schedule/<int:schedule_id>/delete", methods=["POST"])
@login_required
def schedule_delete(group_id, schedule_id):
    """Удаление расписания группы (реально отправляет запрос после подтверждения в UI)."""
    client = get_client()
    try:
        client.delete_group_schedule(schedule_id, group_id)
        return {"ok": True}
    except NavigatorError as e:
        return {"ok": False, "error": str(e)}, 400
    except Exception as e:
        return {"ok": False, "error": str(e)}, 400


@app.route("/group/<int:group_id>/schedule/copy_prev", methods=["POST"])
@login_required
def schedule_copy_prev(group_id):
    """Копирование расписания из прошлого года (реально отправляет запрос после подтверждения в UI)."""
    client = get_client()
    try:
        client.copy_prev_schedule(group_id)
        return {"ok": True}
    except NavigatorError as e:
        return {"ok": False, "error": str(e)}, 400
    except Exception as e:
        return {"ok": False, "error": str(e)}, 400


@app.route("/group/<int:group_id>/update", methods=["POST"])
@login_required
def group_update(group_id):
    """Обновление группы (переименование и/или период обучения / даты приёма заявок).

    Реально отправляет запрос после подтверждения в UI (кнопки «Уверен»/«Отмена»).
    """
    client = get_client()
    try:
        data = (request.get_json(silent=True) or {}).get("data") or {}
        client.update_group(group_id, data)
        return {"ok": True}
    except NavigatorError as e:
        return {"ok": False, "error": str(e)}, 400
    except Exception as e:
        return {"ok": False, "error": str(e)}, 400


def dictionary_name(dictionary, key):
    """Название по id из словаря list[{id,name}] (id может быть str/int)."""
    if dictionary is None:
        return None
    if key in (None, ""):
        return None
    skey = str(key)
    for item in dictionary or []:
        if str(item.get("id")) == skey:
            return item.get("name")
    return None


def dict_map(lst):
    """list[{id,name}] -> {str(id): name} для удобного использования в шаблонах."""
    m = {}
    for item in lst or []:
        m[str(item.get("id"))] = item.get("name")
    return m


@app.route("/group/<int:group_id>/approve", methods=["POST"])
@login_required
@safe
def approve_order(group_id):
    """Подтвердить заявку (initial -> approve)."""
    client = get_client()
    order_id = request.form.get("order_id")
    if not order_id:
        flash("Не указана заявка", "error")
        return redirect(url_for("group_page", group_id=group_id, tab="orders"))
    try:
        client.approve_order(order_id)
        flash(f"Заявка #{order_id} подтверждена", "ok")
    except Exception as e:
        flash(str(e), "error")
    return redirect(url_for("group_page", group_id=group_id, tab="orders"))


@app.route("/group/<int:group_id>/cancel", methods=["POST"])
@login_required
@safe
def cancel_order(group_id):
    """Отменить заявку (в cancel) с выбором причины."""
    client = get_client()
    order_id = request.form.get("order_id")
    reason_id = request.form.get("reason_id")
    comment = (request.form.get("reason_comment") or "").strip()
    if not order_id or not reason_id:
        flash("Не указана заявка или причина отмены", "error")
        return redirect(url_for("group_page", group_id=group_id, tab="orders"))
    try:
        client.cancel_order(order_id, reason_id, comment)
        flash(f"Заявка #{order_id} отменена", "ok")
    except Exception as e:
        flash(str(e), "error")
    return redirect(url_for("group_page", group_id=group_id, tab="orders"))


def _fmt_dt(d):
    """'YYYY-MM-DD' -> 'YYYY-MM-DD 00:00:00' (формат API для приказов)."""
    d = (d or "").strip()
    return d + " 00:00:00" if len(d) == 10 else d


@app.route("/group/<int:group_id>/orders/bulk", methods=["POST"])
@login_required
def bulk_orders(group_id):
    """Массовые действия с заявками группы:
    подтверждение (initial->approve), принятие на обучение (approve->study)
    и отчисление (study->deduct).

    Причина (reason_id) обязательна только для отчисления. Для подтверждения и
    принятия причина не запрашивается.
    """
    client = get_client()
    data = request.get_json(silent=True) or {}
    action = (data.get("action") or "").strip()
    items = data.get("orders") or []
    if not isinstance(items, list) or not items:
        return jsonify({"ok": False, "error": "Не выбраны заявки"}), 400

    results = []
    done = 0

    if action == "approve":
        for it in items:
            oid = str(it.get("order_id") or "")
            if not oid:
                continue
            try:
                client.approve_order(oid)
                results.append({"order_id": oid, "ok": True})
                done += 1
            except Exception as e:
                results.append({"order_id": oid, "ok": False, "error": str(e)})

    elif action == "accept":
        date_signing = (data.get("date_signing") or "").strip()
        date_start = (data.get("date_start") or "").strip()
        decree_number = (data.get("decree_number") or "").strip()
        if not (date_signing and date_start and decree_number):
            return jsonify({"ok": False, "error": "Нужны дата приказа, дата начала и номер приказа"}), 400
        for it in items:
            oid = str(it.get("order_id") or "")
            if not oid:
                continue
            try:
                client.accept_to_study(oid, date_signing, date_start, decree_number)
                results.append({"order_id": oid, "ok": True})
                done += 1
            except Exception as e:
                results.append({"order_id": oid, "ok": False, "error": str(e)})

    elif action == "deduct":
        decree_number = (data.get("decree_number") or "").strip()
        date_signing = (data.get("date_signing") or "").strip()
        date_start = (data.get("date_start") or "").strip()
        reason_id = (data.get("reason_id") or "").strip()
        if not (decree_number and date_signing and date_start and reason_id):
            return jsonify({"ok": False, "error": "Нужны номер и дата приказа, дата отчисления и причина"}), 400
        for it in items:
            oid = str(it.get("order_id") or "")
            kid_id = str(it.get("kid_id") or "")
            if not oid or not kid_id:
                continue
            try:
                client.deduct_order(oid, kid_id, group_id, _fmt_dt(date_signing),
                                    _fmt_dt(date_start), decree_number, reason_id)
                results.append({"order_id": oid, "ok": True})
                done += 1
            except Exception as e:
                results.append({"order_id": oid, "ok": False, "error": str(e)})
    else:
        return jsonify({"ok": False, "error": "Неизвестное действие"}), 400

    return jsonify({"ok": True, "done": done,
                    "failed": len(results) - done, "results": results})


# ------------------------------------------------------------------ программы
@app.route("/programs")
@login_required
@safe
def programs():
    client = get_client()
    programs = client.get_programs()
    return render_template("programs.html", programs=programs)


def _combo_index(form):
    """{имя_поля: [[подпись, код], ...]} — разбор текста combobox обратно в коды."""
    out = {}
    for row in form or []:
        for c in row.get("cols", []):
            for fl in c.get("fields", []):
                if fl.get("kind") == "combo":
                    out[fl["name"]] = [[o.get("text") or "", o.get("value")]
                                       for o in fl.get("options", [])]
    return json.dumps(out, ensure_ascii=False)


@app.route("/programs/<int:event_id>")
@login_required
@safe
def program_page(event_id):
    client = get_client()
    program = client.get_program(event_id)
    groups = client.get_groups()
    prog_groups = [g for g in groups if str(g.get("event_id")) == str(event_id)]
    form = _program_form(client, program) if program else None
    return render_template(
        "programs.html",
        programs=[program] if program else [],
        program=program,
        form=form,
        combos=_combo_index(form),
        focus=event_id,
        groups=prog_groups,
    )


@app.route("/programs/<int:event_id>/save", methods=["POST"])
@login_required
def program_save(event_id):
    """Сохранение основных настроек программы (PUT /api/rest/events/{id})."""
    client = get_client()
    try:
        data = (request.get_json(silent=True) or {}).get("data") or {}
        if not data:
            return {"ok": False, "error": "Нет данных для сохранения"}, 400
        client.save_program(event_id, data)
        return {"ok": True}
    except NavigatorError as e:
        return {"ok": False, "error": str(e)}, 400
    except Exception as e:
        return {"ok": False, "error": str(e)}, 400


def _program_form(client, program):
    """Поля формы «Основные настройки программы» (по образцу таба «Основное»
    редактора настоящего навигатора). Значения из сырого ответа программы,
    справочники — живьём с API.

    Возвращает список «рядов»: каждый ряд — {"cols": [ячейки...]}, где ячейка:
      {"label": "...", "fields": [...]}         — обычная ячейка с подписью,
      {"label": "...", "fields": [...], "inline": True} — пара коротких полей в ряд,
      {"fields": [...], "full": True}           — ячейка на всю ширину.
    Поле (field): {"kind": text|textarea|number|combo|checkbox|info, ...}."""
    p_ = program.get

    def dict_opts(name, cur=None):
        """options [{value,text}] из словаря + текущее значение, если его там нет."""
        opts, seen = [], set()
        for i in client.get_dictionary(name):
            k = str(i.get("id"))
            seen.add(k)
            opts.append({"value": k, "text": i.get("name") or k})
        if cur is not None and str(cur) not in seen and str(cur) != "None":
            opts.append({"value": str(cur), "text": str(cur)})
        return opts

    def f(kind, name, label, value, **kw):
        d = {"kind": kind, "name": name, "label": label, "value": value}
        d.update(kw)
        return d

    def combo(name, label, value, options, multiple=False, depends=None,
              allow_empty=True, listwrap=False, placeholder="Начните вводить…"):
        """Combobox: value подставляется как подпись (label), а не код.

        options: [{value(код), text(подпись)}]. Наружу отдаём display (текст в поле),
        selected (коды) и labels (подписи кодов — для чипов множественного выбора).
        """
        codes = [str(c) for c in (value or [])] if multiple else \
                ([str(value)] if value not in (None, "", "None") else [])
        by_val = {o["value"]: o.get("text") or o["value"] for o in options}
        labels = [by_val.get(c, c) for c in codes]
        return f("combo", name, label, value, options=options, multiple=multiple,
                 depends=depends, allow_empty=allow_empty, listwrap=listwrap,
                 placeholder=placeholder, display=", ".join(labels) if multiple
                 else (labels[0] if labels else ""),
                 selected=codes, labels=labels,
                 codes_json=json.dumps(codes if multiple else (codes[0] if codes else ""),
                                       ensure_ascii=False))

    def num(name, label, value, minv=0, maxv=100, step="0.5", pre=None):
        return f("number", name, label, value, min=minv, max=maxv, step=step, pre=pre)

    def txt(name, label, value, maxlength):
        return f("text", name, label, value, maxlength=maxlength)

    def check(name, label, value):
        return f("checkbox", name, label, bool(value))

    def info(label, value):
        return f("info", None, label,
                 value if value is not None and str(value).strip() != "" else "—")

    def col(field, label=None):
        return {"label": label, "fields": [field]}

    def pair(label, *fields):
        return {"label": label, "fields": list(fields), "inline": True}

    def stacked(*fields):
        return {"label": None, "fields": list(fields)}

    states = {str(i.get("id")): i.get("name") for i in client.get_dictionary("navStatus")}
    units = [{"value": str(u), "text": t} for u, t in
             ((3, "день"), (4, "неделя"), (5, "месяц"), (6, "год"))]
    level_value = (program.get("levels") or program.get("level_set") or [""])[0]
    reg_projects = [{"value": str(r.get("id")), "text": r.get("name") or ""}
                    for r in client.get_significant_regional_projects()]

    rows = [
        {"cols": [
            col(combo("program_type_full", "Полный тип программы",
                    str(p_("program_type_full") or ""),
                    dict_opts("programTypeFull", p_("program_type_full")), allow_empty=False)),
            col(txt("full_name", "Полное наименование", p_("full_name"), 250)),
        ]},
        {"cols": [
            col(txt("name", "Публичное наименование", p_("name"), 65)),
            col(combo("program_type", "Тип программы", str(p_("program_type") or ""),
                    dict_opts("navProgramType", p_("program_type")), allow_empty=False)),
        ]},
        {"cols": [
            {"label": None, "full": True,
             "fields": [f("textarea", "announce", "Краткое описание", p_("announce"),
                          maxlength=140)]},
        ]},
        {"cols": [
            col(combo("education_form_v2", "Форма обучения", str(p_("education_form_v2") or ""),
                    dict_opts("educationFormV2"), allow_empty=False)),
            col(combo("level_set", "Уровни программы", level_value,
                    dict_opts("EventLevelsDict"), allow_empty=True, listwrap=True)),
        ]},
        {"cols": [
            pair("Продолжительность",
                 num("length", "", p_("length"), 1, 100000, "1"),
                 combo("length_unit", "", str(p_("length_unit") or ""), units, allow_empty=False)),
            pair("Возрастные ограничения, лет",
                 num("age_from", "", p_("age_from"), 0, 100, "0.5", pre="от"),
                 num("age_to", "", p_("age_to"), 0, 100, "0.5", pre="до")),
        ]},
        {"cols": [
            col(combo("domain", "Область", str(p_("domain") or ""),
                    dict_opts("eventDomainDict"), allow_empty=False)),
            col(combo("significant_project", "Значимый федеральный проект",
                    str(p_("significant_project") or ""),
                    dict_opts("navSignificantProject", p_("significant_project")))),
        ]},
        {"cols": [
            col(combo("significant_regional_project_ids", "Значимый региональный проект",
                    program.get("significant_regional_project_ids") or [], reg_projects,
                    multiple=True)),
            stacked(check("is_ovz", "ОВЗ", program.get("is_ovz")),
                    combo("ovz_diseases", "Заболевание", program.get("ovz_diseases") or [],
                        dict_opts("navPfdodDiseases"), multiple=True, depends="is_ovz")),
        ]},
        {"cols": [
            stacked(check("is_invalid_adapted", "Адаптирована для инвалидов",
                          program.get("is_invalid_adapted")),
                    combo("program_type_for_disabled", "Тип программы",
                        str(p_("program_type_for_disabled") or ""),
                        dict_opts("programTypeForDisabled", p_("program_type_for_disabled")),
                        depends="is_invalid_adapted")),
            col(info("Статус", states.get(str(p_("state"))))),
        ]},
        {"cols": [
            col(info("Учреждение", p_("partner_name"))),
            col(info("Муниципалитет", p_("municipality_name"))),
        ]},
        {"cols": [
            {"label": None, "full": True,
             "fields": [info("Направленность",
                             " / ".join(x for x in (p_("section"), p_("sub_section")) if x))]},
        ]},
    ]
    return rows


# ------------------------------------------------------------------ ЧаВо
@app.route("/faq")
@login_required
@safe
def faq():
    return render_template("faq.html")


# ------------------------------------------------------------------ заявки
@app.route("/orders")
@login_required
@safe
def orders():
    client = get_client()
    state = request.args.get("state", "")

    if state:
        state = state.split(",") if "," in state else state
    kwargs = {}
    if state:
        kwargs["state"] = state

    # сколько заявок показывать (по умолчанию 100)
    try:
        limit = int(request.args.get("limit") or 100)
    except Exception:
        limit = 100
    limit = min(max(limit, 10), 500)

    # год заявок = год сессии (единый на всё приложение), меняется через
    # навбар ИЛИ через селект года на этой странице (оба идут через /set_year)
    orders = client.get_orders(length=limit, **kwargs)
    all_states = client.get_status_dictionary()
    group_names = _group_names(client)
    # число «новых» (статус initial) за год сессии — для счётчика в навбаре
    try:
        initial_count = len(client.get_orders(state="initial", academic_year=client.year, length=500))
    except Exception:
        initial_count = 0

    return render_template(
        "orders.html",
        orders=orders,
        all_states=all_states,
        cur_state=request.args.get("state", ""),
        cur_year=_client_year(),
        cur_limit=limit,
        cancel_reasons=client.get_cancel_reasons("initial"),
        initial_count=initial_count,
        group_names=group_names,
    )


# ------------------------------------------------------------------ заявки: деталь и действия (JSON)
def _order_state_detail(order):
    return (order.get("state") or order.get("state_grid") or "").strip()


@app.route("/api/orders_count")
@login_required
@safe
def api_orders_count():
    """Число новых заявок (статус initial) за текущий учебный год сессии.

    Лёгкий фоновый запрос для бейджа в навбаре. Только чтение.
    Считаем под тем же годом (клиентский self.year), что и вкладка «Заявки».
    """
    client = get_client()
    orders = client.get_orders(state="initial", academic_year=client.year, length=500)
    return jsonify({"ok": True, "count": len(orders)})


@app.route("/orders/<int:order_id>/detail")
@login_required
@safe
def order_detail(order_id):
    """Вся информация по заявке (JSON) для панели на странице заявок."""
    client = get_client()
    order = client.get_order(order_id)
    state = _order_state_detail(order)
    reasons = client.get_cancel_reasons(state) if state in ("initial", "approve") else client.get_cancel_reasons("initial")
    # полные контакты родителя (без маски) — отдельный запрос siteuser по site_user_id
    site_user = client.get_site_user(order.get("site_user_id"))
    gid = order.get("fact_group_id") or order.get("group_id")
    gn = _group_names(client).get(str(gid)) if gid else None
    return jsonify({"ok": True, "order": order, "state": state,
                    "cancel_reasons": reasons, "site_user": site_user,
                    "group_name": gn["name"] if gn else None,
                    "group_program": gn["program"] if gn else None})


@app.route("/orders/<int:order_id>/approve", methods=["POST"])
@login_required
@safe
def order_approve(order_id):
    client = get_client()
    try:
        client.approve_order(order_id)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/orders/<int:order_id>/cancel", methods=["POST"])
@login_required
@safe
def order_cancel(order_id):
    client = get_client()
    reason_id = (request.form.get("reason_id") or "").strip()
    comment = (request.form.get("reason_comment") or "").strip()
    if not reason_id:
        return jsonify({"ok": False, "error": "Не выбрана причина отмены"}), 400
    try:
        client.cancel_order(order_id, reason_id, comment)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/orders/<int:order_id>/accept", methods=["POST"])
@login_required
@safe
def order_accept(order_id):
    client = get_client()
    date_signing = (request.form.get("date_signing") or "").strip()
    date_start = (request.form.get("date_start") or "").strip()
    decree_number = (request.form.get("decree_number") or "").strip()
    if not (date_signing and date_start and decree_number):
        return jsonify({"ok": False, "error": "Нужны дата приказа, дата начала и номер приказа"}), 400
    try:
        client.accept_to_study(order_id, date_signing, date_start, decree_number)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/group/<int:group_id>/transfer_groups")
@login_required
@safe
def group_transfer_groups(group_id):
    """Целевые группы для перевода детей из указанной группы (JSON)."""
    client = get_client()
    groups = client.get_transfer_groups(group_id)
    return jsonify({
        "ok": True,
        "groups": [
            {"id": g.get("id"), "name": g.get("name"), "program_name": g.get("program_name")}
            for g in groups
        ],
    })


@app.route("/group/<int:group_id>/financing")
@login_required
@safe
def group_financing(group_id):
    """Источники финансирования группы (JSON) — для диалога перевода."""
    client = get_client()
    g = client.get_group(group_id)
    sources = (g.get("financing_sources") if isinstance(g, dict) else None) or []
    names = dict_map(client.get_dictionary("eventGroupFinancingSource"))
    out = []
    for s in sources:
        val = str(s.get("financing_source"))
        out.append({"value": val, "label": names.get(val) or ("Источник " + val)})
    return jsonify({"ok": True, "financing_sources": out})


@app.route("/orders/transfer", methods=["POST"])
@login_required
@safe
def orders_transfer():
    """Массовый перевод заявок из группы в группу с оформлением приказа.

    Тело JSON: {group_id_to, financing_source, academic_year_id, decree_number,
    date_signing, date_start, orders:[{order_id, kid_id, group_id}]}.
    Все заявки должны быть из одной исходной группы (общий приказ).

    Требует прав администратора (ресурс MovementsReestrTransfer), поэтому
    используется админ-клиент. Если админ реально не вошёл — возвращаем
    need_admin, чтобы фронтенд предложил войти.
    """
    if not _has_admin_client():
        return jsonify({
            "ok": False, "need_admin": True,
            "error": "Для перевода требуется вход администратора",
        }), 403
    client = get_admin_client()
    data = request.get_json(silent=True) or {}
    items = data.get("orders") or []
    group_id_to = str(data.get("group_id_to") or "").strip()
    financing_source = str(data.get("financing_source") or "").strip()
    academic_year_id = data.get("academic_year_id")
    decree_number = (data.get("decree_number") or "").strip()
    date_signing = (data.get("date_signing") or "").strip()
    date_start = (data.get("date_start") or "").strip()

    if not items:
        return jsonify({"ok": False, "error": "Не выбраны заявки"}), 400
    if not (group_id_to and financing_source and academic_year_id
            and decree_number and date_signing and date_start):
        return jsonify({"ok": False, "error":
                        "Заполните целевую группу, источник финансирования, "
                        "год, номер и даты приказа"}), 400

    src = {str(it.get("group_id") or "") for it in items if it.get("group_id")}
    if len(src) != 1:
        return jsonify({"ok": False, "error":
                        "Перевод возможен только для заявок одной группы"}), 400
    group_id = next(iter(src))

    kid_ids, order_ids = [], []
    for it in items:
        oid = str(it.get("order_id") or "")
        kid = str(it.get("kid_id") or "")
        if oid and kid:
            order_ids.append(oid)
            kid_ids.append(kid)
    if not order_ids:
        return jsonify({"ok": False, "error": "Нет заявок с ребёнком"}), 400

    try:
        res = client.transfer_orders(
            group_id, group_id_to, kid_ids, order_ids, financing_source,
            academic_year_id, decree_number, _fmt_dt(date_signing), _fmt_dt(date_start),
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400

    # ответ: data = {"order_<id>": [ошибки...]}; пусто — успех
    results = []
    failed = 0
    d = client._data(res) if isinstance(res, dict) else None
    if isinstance(d, dict):
        for oid in order_ids:
            errs = d.get(f"order_{oid}") or d.get(oid)
            if errs:
                failed += 1
                if isinstance(errs, list):
                    err = "; ".join(str(x) for x in errs)
                else:
                    err = str(errs)
                results.append({"order_id": oid, "ok": False, "error": err})
            else:
                results.append({"order_id": oid, "ok": True})
    else:
        results = [{"order_id": oid, "ok": True} for oid in order_ids]

    return jsonify({"ok": True, "done": len(order_ids) - failed,
                    "failed": failed, "results": results, "group_id_to": group_id_to})


@app.route("/group/<int:group_id>/contacts")
@login_required
@safe
def group_contacts(group_id):
    """Список заявок группы (все статусы) с полными контактами представителя
    (без маски, через siteuser) — для модалки 'Получить контакт. данные'.
    Клиент фильтрует по выбранным типам (чекбоксы)."""
    client = get_client()
    # заявки берём под годом набора (enroll_year), как и счётчики на главной —
    # заявки регистрируются под годом набора, а не годом посещаемости
    orders = client.get_orders(group_id=group_id, academic_year=client.enroll_year, length=500)
    items = []
    for o in orders:
        st = (o.get("state_grid") or o.get("state") or "").strip()
        if not st:
            continue
        su = client.get_site_user(o.get("site_user_id")) or {}
        kid_fio = o.get("kid_last_name", "") + " " + o.get("kid_first_name", "") + " " + o.get("kid_patro_name", "")
        kid_fio = " ".join(kid_fio.split())
        bd = (o.get("kid_birthday") or "")
        if bd:
            bd = str(bd)[:10]
        items.append({
            "id": o.get("id"),
            "state": st,
            "rep_fio": su.get("fio") or o.get("user_fio") or "",
            "phone": su.get("phone") or o.get("user_phone") or "",
            "email": su.get("email") or o.get("user_email") or "",
            "kid_fio": kid_fio or o.get("kid_fio") or "",
            "kid_birthday": bd,
            "kid_age": o.get("kid_age"),
        })
    return jsonify({"ok": True, "group_id": group_id, "count": len(items), "contacts": items})


# ------------------------------------------------------------------ быстрое действие: поиск ребёнка
@app.route("/search_kid")
@login_required
@safe
def search_kid():
    # поиск детей требует прав администратора — используем админ-клиент
    # (если админ не вошёл, get_admin_client вернёт обычный клиент)
    client = get_admin_client()
    q = request.args.get("q", "")
    if not q:
        return jsonify([])
    return jsonify(client.search_kid(q))


# ------------------------------------------------------------------ функции (перенесено из pomoika.py)
def _kid_full(o):
    return " ".join(str(o.get(k) or "") for k in ("kid_last_name", "kid_first_name", "kid_patro_name")).strip()


def _plain(s):
    """Текст без HTML-тегов (type_details навигатора содержит ссылки)."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s or "")).strip()


def _group_names(client):
    """{str(group_id): {name, program}} для всех групп года (имя + программа)."""
    try:
        return {
            str(g.get("id")): {
                "name": g.get("name") or f"#{g.get('id')}",
                "program": g.get("program_name") or "",
            }
            for g in client.get_groups()
        }
    except NavigatorError:
        return {}


@app.route("/group/<int:group_id>/members")
@login_required
@safe
def group_members(group_id):
    """Список активных обучающихся группы (чтение)."""
    client = get_client()
    members = client.get_members(group_id)
    rows = []
    for m in members:
        if int(m.get("type_active", 1)) != 1:
            continue
        rows.append({
            "id": m.get("kid_id"),
            "name": _kid_full(m) or m.get("kid_fio") or "",
            "birthday": (m.get("kid_birthday") or "")[:10],
            "age": m.get("kid_age"),
        })
    return jsonify({"ok": True, "group_id": group_id, "rows": rows})


@app.route("/group/<int:group_id>/order_preview", methods=["POST"])
@login_required
@safe
def order_preview(group_id):
    """ПРЕДПРОСМОТР (без отправки!) заявки на зачисление ребёнка в группу.

    Строит точный payload, который БЫЛ БЫ отправлен в /api/rest/order,
    и возвращает его — НИКАКОЙ запрос в навигатор не выполняется.
    """
    client = get_client()
    kid_id = (request.form.get("kid_id") or request.form.get("kid") or "").strip()
    site_user_id = (request.form.get("site_user_id") or "").strip()
    if not kid_id or not site_user_id:
        return jsonify({"ok": False, "error": "Выберите ребёнка (нужен id и site_user_id)"}), 400
    group = client.get_group(group_id)
    payload = {"data": {
        "event_id": group.get("event_id"),
        "state": "initial",
        "certificate_number": "нет",
        "decree_enrollment_number": "нет",
        "decree_deduction_number": "нет",
        "program_is_pfdod": False,
        "kid_is_approved": False,
        "is_online_payments_allowed": False,
        "academic_year_id": client.enroll_year or client.year,
        "certificate_certificate_number": "",
        "rpgu_deadline_date": None,
        "kid_birthday": None,
        "deadline": None,
        "created_ts": None,
        "date_enroll": None,
        "date_deduct": None,
        "rpgu_overdue_deadline": False,
        "group_id": str(group_id),
        "kid_id": str(kid_id),
        "site_user_id": str(site_user_id),
    }}
    return jsonify({
        "ok": True,
        "endpoint": "POST /api/rest/order",
        "preview": payload,
        "note": "Запрос НЕ отправлен — только предпросмотр.",
    })


# ============================ ПРИНУДИТЕЛЬНАЯ ЗАЯВКА ДЕТЕЙ В ГРУППУ ============================
# Аналог пункта 10 помойки (forced_child_adding): файл со строками
# «ФИО<TAB>фрагмент программы», интерактивный поиск ребёнка, выбор группы.
# Действия ТРЕБУЮТ прав администратора — в интерфейсе помечаются.
@app.route("/forced/search", methods=["POST"])
@login_required
def forced_search():
    """Поиск детей по строкам «ФИО[TAB]фрагмент» + список групп для выбора.

    НИЧЕГО не создаёт. Для каждой строки возвращает найденных кандидатов
    (из /api/rest/safe/kid) и множество групп, отфильтрованных по фрагменту
    программы. Фронтенд сам строит интерактивный выбор.
    Используется админ-клиент (см. get_admin_client).
    """
    client = get_admin_client()
    try:
        data = request.get_json(silent=True) or {}
    except Exception:
        data = {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"ok": False, "error": "Введите список детей (ФИО [TAB] фрагмент программы)"}), 400

    lines = []
    try:
        all_groups = client.get_groups() or []
    except Exception as e:
        return jsonify({"ok": False, "error": "Не удалось получить группы: " + str(e)}), 502
    # индексация групп по программе для быстрого фильтра
    groups_index = {}  # event_id -> [group, ...]
    for g in all_groups:
        groups_index.setdefault(str(g.get("event_id")), []).append(g)

    for raw in text.splitlines():
        s = raw.rstrip("\r").strip()
        if not s:
            continue
        parts = s.split("\t")
        fio = (parts[0] or "").strip()
        fragment = (parts[1] if len(parts) > 1 else "").strip()
        if not fio:
            continue
        candidates = []
        try:
            candidates = client.search_kid(fio) or []
        except NavigatorError as e:
            candidates = []
            lines.append({"fio": fio, "fragment": fragment, "candidates": [],
                          "groups": [], "error": str(e)})
            continue
        # группы, где название программы содержит фрагмент (если он указан)
        matched = []
        if fragment:
            fl = fragment.lower()
            for g in all_groups:
                pname = (g.get("program_name") or "").lower()
                if fl in pname:
                    matched.append(g)
        else:
            matched = list(all_groups)
        lines.append({
            "fio": fio,
            "fragment": fragment,
            "candidates": candidates,
            "groups": [{
                "id": g.get("id"),
                "name": g.get("name"),
                "program_name": g.get("program_name"),
                "teacher": g.get("teacher"),
                "event_id": g.get("event_id"),
            } for g in matched],
            "error": None,
        })

    return jsonify({"ok": True, "lines": lines,
                    "all_groups": [{
                        "id": g.get("id"),
                        "name": g.get("name"),
                        "program_name": g.get("program_name"),
                        "teacher": g.get("teacher"),
                        "event_id": g.get("event_id"),
                    } for g in all_groups]})


@app.route("/forced/create", methods=["POST"])
@login_required
def forced_create():
    """Создание заявок (админ-действие!). Принимает данные по каждой строке:
    {"orders": [{"kid_id":…, "site_user_id":…, "group_id":…}, …]}
    Для каждой пары ребёнок+группа отправляется POST /api/rest/order (state=initial).
    Используется админ-клиент (см. get_admin_client).
    """
    client = get_admin_client()
    try:
        data = request.get_json(silent=True) or {}
    except Exception:
        data = {}
    orders = data.get("orders")
    if not isinstance(orders, list) or not orders:
        return jsonify({"ok": False, "error": "Нет заявок для создания"}), 400

    results = []
    created = 0
    for item in orders:
        kid_id = (item.get("kid_id") or "").strip()
        site_user_id = (item.get("site_user_id") or "").strip()
        group_id = (item.get("group_id") or "").strip()
        res = {"fio": item.get("fio") or "", "kid_id": kid_id, "group_id": group_id}
        if not kid_id or not site_user_id or not group_id:
            res["ok"] = False
            res["error"] = "Не выбраны данные (ребёнок или группа)"
            results.append(res)
            continue
        try:
            group = client.get_group(int(group_id))
        except Exception as e:
            res["ok"] = False
            res["error"] = f"Группа не найдена: {e}"
            results.append(res)
            continue
        try:
            client.create_order(
                group.get("event_id"), group_id, kid_id, site_user_id, "initial"
            )
            res["ok"] = True
            res["group_name"] = " ".join(str(x) for x in
                [group.get("program_name"), group.get("name")] if x)
            created += 1
        except NavigatorError as e:
            res["ok"] = False
            res["error"] = str(e)
        results.append(res)

    return jsonify({"ok": True, "created": created,
                    "failed": len(results) - created, "results": results})


@app.route("/group/<int:group_id>/close_day_preview", methods=["POST"])
@login_required
@safe
def close_day_preview(group_id):
    """ПРЕДПРОСМОТР (без отправки!) «закрытия дня»: случайная посещаемость
    по всем активным детям + запись занятия (КТП). Ничего не отправляет."""
    import random as _r
    client = get_client()
    date = (request.form.get("date") or "").strip()
    theme = (request.form.get("theme") or "").strip()
    type_id = (request.form.get("type_id") or "").strip()
    description = (request.form.get("description") or "").strip()
    try:
        percent = int(request.form.get("percent") or "")
    except Exception:
        percent = 80
    if not date:
        return jsonify({"ok": False, "error": "Укажите дату"}), 400
    date_visit = date[:10]
    members = client.get_members(group_id)
    attendance = []
    _r.seed()
    for m in members:
        if int(m.get("type_active", 1)) != 1:
            continue
        visit = _r.randint(0, 99) < percent
        attendance.append({"date": date_visit, "group_id": str(group_id),
                           "kid_id": m.get("kid_id"), "value": visit})
    ktp_payload = {"data": {
        "date": date + " 00:00:00",
        "group_id": str(group_id),
        "theme": theme,
        "types": [str(type_id)] if type_id else [],
        "description": description,
    }}
    return jsonify({
        "ok": True,
        "attendance_endpoint": "POST /api/attendance/save",
        "attendance_total": len(attendance),
        "attendance_preview": attendance[:5],
        "ktp_endpoint": "POST /api/event-group-lessons/upsert",
        "ktp_preview": ktp_payload,
        "note": "Запрос НЕ отправлен — только предпросмотр.",
    })


@app.route("/api/reports")
@login_required
@safe
def api_reports():
    """Отчёты (только чтение, безопасно).

    kind: by_age | by_program | problem_groups | duplicates
    Все данные берутся из кэшированных (read-only) вызовов.
    """
    client = get_client()
    kind = request.args.get("kind", "by_age")
    groups = client.get_groups()

    # фильтр по выбранным группам (id через запятую)
    group_ids_param = request.args.get("group_ids", "")
    if group_ids_param:
        selected_ids = set(g.strip() for g in group_ids_param.split(",") if g.strip())
        if selected_ids:
            groups = [g for g in groups if str(g.get("id")) in selected_ids]

    gname = {str(g.get("id")): (g.get("program_name") or "") + " " + (g.get("name") or "")
             for g in groups}

    # один обход всех групп: считаем детей, возраста, программы, дубликаты
    per_group_size = {}
    ages = {}
    prog = {}
    kid_groups = {}

    if kind in ("by_age", "by_program", "duplicates"):
        for g in groups:
            gid = str(g.get("id"))
            pname = g.get("program_name") or f"Программа #{g.get('event_id')}"
            try:
                members = client.get_members(gid)
            except Exception:
                members = []
            prog.setdefault(pname, 0)
            for m in members:
                if int(m.get("type_active", 1)) != 1:
                    continue
                per_group_size[gid] = per_group_size.get(gid, 0) + 1
                a = m.get("kid_age")
                if a is not None:
                    ages[str(a)] = ages.get(str(a), 0) + 1
                prog[pname] += 1
                kid_id = str(m.get("kid_id")) if m.get("kid_id") is not None else None
                if kid_id:
                    kid_groups.setdefault(kid_id, set()).add(gid)

    if kind == "by_age":
        rows = [{"age": int(k), "count": v} for k, v in ages.items()]
        rows.sort(key=lambda r: r["age"])
        return jsonify({"ok": True, "kind": "by_age", "rows": rows,
                        "total": sum(ages.values())})

    if kind == "by_program":
        rows = [{"program": k, "count": v} for k, v in prog.items()]
        rows.sort(key=lambda r: r["count"], reverse=True)
        return jsonify({"ok": True, "kind": "by_program", "rows": rows,
                        "total": sum(prog.values())})

    if kind == "problem_groups":
        try:
            mn = int(request.args.get("min") or 0)
        except Exception:
            mn = 0
        # подсчитаем размер групп (для надёжности используем активных детей)
        for g in groups:
            gid = str(g.get("id"))
            if gid not in per_group_size:
                try:
                    members = client.get_members(gid)
                except Exception:
                    members = []
                per_group_size[gid] = sum(1 for m in members if int(m.get("type_active", 1)) == 1)
        rows = [{"program": g.get("program_name"), "name": g.get("name"),
                 "id": g.get("id"), "size": per_group_size.get(str(g.get("id")), 0)}
                for g in groups if per_group_size.get(str(g.get("id")), 0) < mn]
        rows.sort(key=lambda r: r["size"])
        return jsonify({"ok": True, "kind": "problem_groups", "rows": rows, "min": mn})

    if kind == "duplicates":
        # статусы для фильтрации (по умолчанию — все)
        statuses_param = request.args.get("statuses", "")
        allowed_statuses = set()
        if statuses_param:
            allowed_statuses = set(s.strip() for s in statuses_param.split(",") if s.strip())

        # собираем заявки по группам: kid_id -> {group_id: status}
        kid_groups = {}
        kid_names = {}
        for g in groups:
            gid = str(g.get("id"))
            try:
                orders = client.get_orders(group_id=gid, academic_year=client.enroll_year)
            except Exception:
                orders = []
            for o in orders:
                st = (o.get("state") or o.get("state_grid") or "").strip()
                if allowed_statuses and st not in allowed_statuses:
                    continue
                kid_id = str(o.get("kid_id")) if o.get("kid_id") is not None else None
                if not kid_id:
                    continue
                kid_groups.setdefault(kid_id, {})[gid] = st
                nm = _kid_full(o)
                if nm:
                    kid_names[kid_id] = nm

        rows = []
        for kid_id, gmap in kid_groups.items():
            if len(gmap) > 1:
                groups_info = []
                for gid in sorted(gmap.keys()):
                    groups_info.append({
                        "group": gname.get(gid, gid),
                        "status": gmap[gid]
                    })
                rows.append({
                    "name": kid_names.get(kid_id, kid_id),
                    "groups": groups_info,
                    "count": len(groups_info)
                })
        rows.sort(key=lambda r: r["count"], reverse=True)
        return jsonify({"ok": True, "kind": "duplicates", "rows": rows,
                        "total": len(rows)})

    return jsonify({"ok": False, "error": "Неизвестный вид отчёта"}), 400


# ============================ ОБРАЩЕНИЯ РАЗРАБОТЧИКУ ============================
# Токен GitHub хранится отдельным файлом (не в git): web_version/.github_token
_GH_TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".github_token")
_GH_REPO = "Casionale/Navigator-for-people"
_GH_API = "https://api.github.com/repos"


def _load_gh_token():
    try:
        with open(_GH_TOKEN_FILE, "r", encoding="utf-8") as f:
            tok = f.read().strip()
        return tok or None
    except Exception:
        return None


@app.route("/api/feedback", methods=["POST"])
@login_required
@safe
def api_feedback():
    """Создаёт обращение к разработчику как GitHub issue (от аккаунта владельца)."""
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"ok": False, "error": "Пустое сообщение"}), 400
    if len(text) > 8000:
        return jsonify({"ok": False, "error": "Сообщение слишком длинное"}), 400
    if not app.config.get("GH_TOK"):
        app.config["GH_TOK"] = _load_gh_token()
    tok = app.config.get("GH_TOK")
    if not tok:
        return jsonify({"ok": False, "error": "GitHub токен не настроен на сервере"}), 500

    title = (text.split("\n")[0] or "Обращение").strip()[:80]
    body = ("**От кого:** " + str(session.get("user_name", "?")) +
            "\n\n---\n\n" + text)
    payload = json.dumps({"title": title, "body": body}).encode("utf-8")

    try:
        req = urllib.request.Request(
            f"{_GH_API}/{_GH_REPO}/issues",
            data=payload,
            method="POST",
            headers={
                "Authorization": "Bearer " + tok,
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        return jsonify({"ok": True, "url": result.get("html_url", ""),
                        "number": result.get("number")})
    except urllib.error.HTTPError as e:
        return jsonify({"ok": False, "error": f"GitHub API: {e.code} {e.reason}"}), 502
    except Exception as e:
        return jsonify({"ok": False, "error": "Ошибка отправки: " + str(e)}), 502


# ============================ НОВОСТИ / CHANGELOG ============================
# Файл новостей: web_version/CHANGELOG.md.
# Формат записи: блок начинается с заголовка первого уровня
#   # ДД.ММ.ГГГГ — Заголовок
# затем идут строки текста (обычный текст / HTML). Записи разбираются сверху вниз.
_NEWS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "CHANGELOG.md")


def _parse_news(filepath):
    if not os.path.exists(filepath):
        return []
    keys = ["date", "title", "text"]
    items = []
    cur = None
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if stripped.startswith("# "):
                if cur:
                    items.append(cur)
                cur = {"date": "", "title": "", "text": ""}
                head = stripped[2:].strip()
                if "—" in head:
                    d, _, t = head.partition("—")
                    cur["date"] = d.strip()
                    cur["title"] = t.strip()
                else:
                    cur["title"] = head
            elif cur:
                if stripped == "":
                    cur["text"] += "\n"
                else:
                    cur["text"] += stripped + "\n"
    if cur:
        items.append(cur)
    return items


@app.route("/api/news")
@login_required
@safe
def api_news():
    """Возвращает новости (changelog). Сверху — самые свежие."""
    items = _parse_news(_NEWS_FILE)
    return jsonify({"ok": True, "items": items})


if __name__ == "__main__":
    import webbrowser
    port = 5000
    webbrowser.open(f"http://127.0.0.1:{port}/login")
    app.run(debug=True, port=port)
