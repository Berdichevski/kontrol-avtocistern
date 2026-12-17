from __future__ import annotations

from collections import OrderedDict, deque
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
import math
from pathlib import Path
import secrets
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from tanker_watch import __version__
from tanker_watch.modes import TEST_MODE, WORK_MODE
from tanker_watch.security import (
    SlidingWindowRateLimiter,
    client_is_allowed,
    constant_time_secret_matches,
    parse_allowed_networks,
)
from tanker_watch.second_stage_report import SecondStageReportStore
from tanker_watch.subscribers import SubscriberCapacityError, SubscriberStore
from tanker_watch.user_admin import USERS_HTML


LOG = logging.getLogger(__name__)
Polygon = tuple[tuple[float, float], ...]
VALID_MODES = {WORK_MODE, TEST_MODE}
SESSION_COOKIE = "tw_session"
MAX_DASHBOARD_SESSIONS = 64
MAX_STREAM_CLIENTS = 8
MAX_DASHBOARD_CONNECTIONS = 32


@dataclass(frozen=True)
class _DashboardSession:
    csrf_token: str
    client_address: str
    expires_at: float


class DashboardAccessController:
    """IP allowlist, login sessions, CSRF tokens and bounded request rates."""

    def __init__(
        self,
        *,
        access_token: str | None,
        allowed_networks: tuple[str, ...],
        session_hours: float,
    ) -> None:
        import hashlib

        self.enabled = bool(access_token)
        self._expected_digest = (
            hashlib.sha256(access_token.encode("utf-8")).digest()
            if access_token
            else b""
        )
        self._networks = parse_allowed_networks(allowed_networks)
        self._session_seconds = session_hours * 3600
        self._sessions: OrderedDict[str, _DashboardSession] = OrderedDict()
        self._lock = threading.Lock()
        self._request_limiter = SlidingWindowRateLimiter(240, 60, max_keys=256)
        self._login_limiter = SlidingWindowRateLimiter(5, 15 * 60, max_keys=256)
        self._streams = threading.BoundedSemaphore(MAX_STREAM_CLIENTS)

    def client_allowed(self, address: str) -> bool:
        return client_is_allowed(address, self._networks)

    def request_allowed(self, address: str) -> bool:
        return self._request_limiter.allow(address)

    def login_allowed(self, address: str) -> bool:
        return self._login_limiter.allow(address)

    @property
    def session_seconds(self) -> float:
        return self._session_seconds

    @staticmethod
    def _session_id(cookie_header: str | None) -> str | None:
        if not cookie_header or len(cookie_header) > 4096:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_header)
        except CookieError:
            return None
        morsel = cookie.get(SESSION_COOKIE)
        return morsel.value if morsel is not None else None

    def authenticate(self, cookie_header: str | None, address: str) -> str | None:
        if not self.enabled:
            return ""
        session_id = self._session_id(cookie_header)
        if session_id is None:
            return None
        now = time.monotonic()
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            if session.expires_at <= now or session.client_address != address:
                self._sessions.pop(session_id, None)
                return None
            self._sessions.move_to_end(session_id)
            return session.csrf_token

    def create_session(self, candidate: str, address: str) -> tuple[str, str] | None:
        if not self.enabled or len(candidate) > 256:
            return None
        if not constant_time_secret_matches(candidate, self._expected_digest):
            return None
        session_id = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        session = _DashboardSession(
            csrf_token=csrf_token,
            client_address=address,
            expires_at=time.monotonic() + self._session_seconds,
        )
        with self._lock:
            now = time.monotonic()
            expired = [
                stored_id
                for stored_id, stored in self._sessions.items()
                if stored.expires_at <= now
            ]
            for stored_id in expired:
                self._sessions.pop(stored_id, None)
            while len(self._sessions) >= MAX_DASHBOARD_SESSIONS:
                self._sessions.popitem(last=False)
            self._sessions[session_id] = session
        return session_id, csrf_token

    def acquire_stream(self) -> bool:
        return self._streams.acquire(blocking=False)

    def release_stream(self) -> None:
        self._streams.release()


def normalize_polygon(value: object) -> Polygon | None:
    """Validate and normalize a JSON ROI polygon in frame-relative coordinates."""
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or not 3 <= len(value) <= 32:
        raise ValueError("ROI polygon must contain between 3 and 32 points")
    points: list[tuple[float, float]] = []
    for point in value:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError("ROI polygon points must contain exactly two coordinates")
        x, y = point
        if isinstance(x, bool) or isinstance(y, bool):
            raise ValueError("ROI polygon coordinates must be numbers")
        try:
            x_value, y_value = float(x), float(y)
        except (TypeError, ValueError) as exc:
            raise ValueError("ROI polygon coordinates must be numbers") from exc
        if not all(math.isfinite(item) and 0 <= item <= 1 for item in (x_value, y_value)):
            raise ValueError("ROI polygon coordinates must be between 0 and 1")
        points.append((x_value, y_value))
    return tuple(points)


def load_polygon(path: Path) -> Polygon | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return normalize_polygon(payload.get("polygon")) if isinstance(payload, dict) else None
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        LOG.warning("Не удалось загрузить сохранённую зону %s: %s", path, exc)
        return None


def save_polygon(path: Path, polygon: Polygon | None) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"polygon": [list(point) for point in polygon] if polygon else None}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError as exc:
        LOG.warning("Не удалось сохранить зону %s: %s", path, exc)


LOGIN_HTML = r"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Tanker Watch — вход</title>
  <style nonce="__CSP_NONCE__">
    :root{color-scheme:dark}*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:20px;background:radial-gradient(circle at 20% 0,#17364a,#061019 55%);color:#f3f8fb;font:15px/1.45 "Segoe UI",Arial,sans-serif}.login{width:min(430px,100%);padding:28px;background:#0d1a25;border:1px solid rgba(150,190,215,.22);border-radius:18px;box-shadow:0 24px 70px rgba(0,0,0,.4)}h1{margin:0 0 8px;font-size:25px}p{color:#8ca3b3;margin:0 0 20px}label{display:block;font-size:12px;color:#8ca3b3;margin-bottom:7px}input{width:100%;padding:12px;border:1px solid rgba(150,190,215,.28);border-radius:10px;background:#061019;color:#f3f8fb;font:inherit}button{width:100%;margin-top:12px;padding:12px;border:0;border-radius:10px;background:#40d8e8;color:#061019;font:inherit;font-weight:700;cursor:pointer}.error{color:#ff7b85;margin:0 0 14px}
  </style>
</head>
<body><form class="login" method="post" action="/login" autocomplete="off"><h1>Защищённая панель</h1><p>Введите локальный токен доступа. Он хранится на компьютере с сервисом.</p>__LOGIN_ERROR__<label for="token">Токен доступа</label><input id="token" name="token" type="password" minlength="32" maxlength="256" required autocomplete="current-password"><button type="submit">Войти</button></form></body>
</html>"""


REPORT_HTML = r"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Кадры второго слоя — Tanker Watch</title>
  <style nonce="__CSP_NONCE__">
    :root{color-scheme:dark;--bg:#061019;--panel:#0d1a25;--panel-hi:#122433;--line:rgba(150,190,215,.18);--text:#f3f8fb;--muted:#8ca3b3;--cyan:#40d8e8;--green:#4ddd91;--red:#ff6b76;--amber:#ffbd3d}
    *{box-sizing:border-box}html{scrollbar-color:#294253 var(--bg)}
    body{margin:0;min-height:100vh;background:radial-gradient(circle at 12% -10%,rgba(42,117,153,.28),transparent 36%),linear-gradient(150deg,#081520,var(--bg) 52%,#07131c);color:var(--text);font:15px/1.45 Inter,"Segoe UI",Arial,sans-serif}
    main{width:min(1500px,100%);margin:auto;padding:22px}
    header{display:flex;align-items:center;justify-content:space-between;gap:18px;padding:16px 18px;margin-bottom:16px;background:linear-gradient(135deg,rgba(18,36,51,.94),rgba(10,24,35,.82));border:1px solid var(--line);border-radius:16px;box-shadow:0 16px 50px rgba(0,0,0,.24)}
    .title-wrap{display:flex;align-items:center;gap:13px;min-width:0}.mark{display:grid;place-items:center;width:44px;height:44px;flex:0 0 auto;border-radius:13px;background:linear-gradient(145deg,var(--amber),#ff8b38);color:#071018;font-weight:900}.title{min-width:0}h1{margin:0;font-size:clamp(21px,3vw,30px);letter-spacing:-.025em}.subtitle{margin:2px 0 0;color:var(--muted);font-size:12px}
    a,button{font:inherit}.back,.json-link{display:inline-flex;align-items:center;justify-content:center;min-height:38px;padding:8px 13px;border:1px solid var(--line);border-radius:10px;color:var(--text);background:rgba(6,16,25,.55);text-decoration:none}.back:hover,.json-link:hover{border-color:rgba(64,216,232,.48);color:var(--cyan)}.header-actions{display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end}
    .toolbar{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;align-items:center;padding:14px 16px;margin-bottom:16px;border:1px solid var(--line);border-radius:14px;background:rgba(13,26,37,.86)}
    .summary{display:flex;gap:8px;flex-wrap:wrap}.stat{display:inline-flex;align-items:center;gap:7px;min-height:34px;padding:6px 10px;border:1px solid var(--line);border-radius:999px;color:var(--muted);font-size:12px}.stat strong{color:var(--text);font-size:13px}.stat.accepted strong{color:var(--green)}.stat.rejected strong{color:var(--red)}
    .filters{display:flex;padding:3px;border:1px solid var(--line);border-radius:11px;background:#07131c}.filters button{border:0;border-radius:8px;padding:7px 11px;color:var(--muted);background:transparent;cursor:pointer}.filters button.active{color:#071018;background:var(--cyan);font-weight:750}
    .notice{display:none;padding:24px;border:1px dashed var(--line);border-radius:14px;color:var(--muted);text-align:center}.notice.visible{display:block}.notice.error{color:var(--red);border-color:rgba(255,107,118,.5)}
    .gallery{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}.card{overflow:hidden;border:1px solid var(--line);border-radius:15px;background:linear-gradient(160deg,rgba(18,36,51,.96),rgba(9,21,30,.96));box-shadow:0 12px 34px rgba(0,0,0,.16)}.card.accepted{border-color:rgba(77,221,145,.4)}.card.rejected{border-color:rgba(255,107,118,.36)}
    .photo{position:relative;display:block;width:100%;padding:0;border:0;background:#020507;cursor:zoom-in}.photo img{display:block;width:100%;aspect-ratio:16/9;object-fit:cover}.photo::after{content:"Увеличить";position:absolute;right:10px;bottom:10px;padding:5px 8px;border-radius:8px;background:rgba(3,9,14,.78);color:#fff;font-size:11px;opacity:0;transition:.15s}.photo:hover::after,.photo:focus-visible::after{opacity:1}
    .body{padding:13px}.card-head{display:flex;align-items:flex-start;justify-content:space-between;gap:10px}.decision{display:inline-flex;padding:4px 8px;border-radius:999px;font-size:11px;font-weight:800;text-transform:uppercase;letter-spacing:.04em}.accepted .decision{background:rgba(77,221,145,.13);color:var(--green)}.rejected .decision{background:rgba(255,107,118,.13);color:var(--red)}time{color:var(--muted);font-size:11px;white-space:nowrap}.label{margin:10px 0 12px;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.metrics{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px}.metric{padding:8px;border:1px solid var(--line);border-radius:9px;background:rgba(4,13,20,.42)}.metric span,.metric strong{display:block}.metric span{color:var(--muted);font-size:10px}.metric strong{margin-top:2px;font-size:13px;font-variant-numeric:tabular-nums}.margin-positive{color:var(--green)}.margin-negative{color:var(--red)}.box{margin-top:9px;color:var(--muted);font-size:10px;font-variant-numeric:tabular-nums}
    .more-wrap{display:flex;justify-content:center;padding:22px 0}.more{min-width:210px;padding:11px 18px;border:1px solid rgba(64,216,232,.35);border-radius:11px;background:rgba(64,216,232,.1);color:var(--cyan);cursor:pointer}.more:hover{background:rgba(64,216,232,.17)}.more[hidden]{display:none}
    dialog{width:min(1320px,calc(100% - 24px));padding:0;border:1px solid rgba(150,210,235,.3);border-radius:16px;background:#07131c;color:var(--text);box-shadow:0 30px 100px rgba(0,0,0,.65)}dialog::backdrop{background:rgba(0,5,9,.82);backdrop-filter:blur(7px)}.viewer-head{display:flex;justify-content:space-between;align-items:center;gap:14px;padding:12px 14px;border-bottom:1px solid var(--line)}.viewer-title{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.close{padding:7px 11px;border:1px solid var(--line);border-radius:9px;background:var(--panel-hi);color:var(--text);cursor:pointer}.viewer-image{display:block;width:100%;max-height:80vh;object-fit:contain;background:#020507}
    footer{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;color:var(--muted);font-size:11px;padding:4px 2px 16px}
    @media(max-width:980px){.gallery{grid-template-columns:repeat(2,minmax(0,1fr))}}
    @media(max-width:650px){main{padding:12px}header{align-items:flex-start;flex-direction:column}.header-actions{width:100%;justify-content:stretch}.header-actions a{flex:1}.toolbar{grid-template-columns:1fr}.filters{display:grid;grid-template-columns:repeat(3,1fr)}.gallery{grid-template-columns:1fr}.metrics{grid-template-columns:repeat(2,minmax(0,1fr))}}
  </style>
</head>
<body>
<main>
  <header>
    <div class="title-wrap"><div class="mark">TW</div><div class="title"><h1>Кадры второго слоя</h1><p class="subtitle">Все кандидаты, прошедшие YOLO и проверенные CLIP за последние 48 часов</p></div></div>
    <div class="header-actions"><a class="back" href="/">← Назад к камере</a><a class="json-link" href="/api/second-stage-report.json" target="_blank" rel="noopener">JSON</a></div>
  </header>
  <section class="toolbar" aria-label="Фильтры отчёта">
    <div class="summary"><span class="stat">Всего <strong id="total-count">—</strong></span><span class="stat accepted">Принято <strong id="accepted-count">—</strong></span><span class="stat rejected">Отброшено <strong id="rejected-count">—</strong></span><span class="stat">Показано <strong id="shown-count">—</strong></span></div>
    <div class="filters" role="group" aria-label="Решение второго слоя"><button type="button" class="active" data-filter="all">Все</button><button type="button" data-filter="accepted">Приняты</button><button type="button" data-filter="rejected">Отброшены</button></div>
  </section>
  <div id="loading" class="notice visible">Загружаю отчёт…</div>
  <div id="empty" class="notice">Для выбранного фильтра кадров пока нет.</div>
  <div id="error" class="notice error">Не удалось загрузить отчёт. Обновите страницу.</div>
  <section id="gallery" class="gallery" aria-live="polite"></section>
  <div class="more-wrap"><button id="load-more" class="more" type="button" hidden>Показать ещё</button></div>
  <footer><span>Кадры автоматически удаляются через 48 часов</span><span>Tanker Watch v__APP_VERSION__</span></footer>
</main>
<dialog id="viewer"><div class="viewer-head"><strong id="viewer-title" class="viewer-title">Кадр проверки</strong><button id="viewer-close" class="close" type="button">Закрыть</button></div><img id="viewer-image" class="viewer-image" alt="Кадр проверки второго слоя"></dialog>
<script nonce="__CSP_NONCE__">
  const pageSize=48;
  const q=id=>document.getElementById(id);
  const esc=value=>String(value).replace(/[&<>'"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
  const percent=value=>`${Math.round(Number(value||0)*100)}%`;
  const signedPercent=value=>`${Number(value)>=0?'+':''}${Math.round(Number(value||0)*100)}%`;
  const safeImage=value=>/^\/api\/second-stage-report\/\d+\.jpg$/.test(String(value))?String(value):'';
  let report=[],filter='all',visible=pageSize;
  function filtered(){return report.filter(item=>filter==='all'||(filter==='accepted'&&item.accepted)||(filter==='rejected'&&!item.accepted));}
  function card(item){
    const accepted=Boolean(item.accepted),state=accepted?'accepted':'rejected',decision=accepted?'Принят':'Отброшен';
    const image=safeImage(item.image_url),when=new Date(item.checked_at),time=Number.isNaN(when.valueOf())?'—':when.toLocaleString('ru-RU');
    const box=Array.isArray(item.box)?item.box.map(Number).filter(Number.isFinite).join(', '):'—';
    const margin=Number(item.margin||0);
    return `<article class="card ${state}"><button class="photo" type="button" data-view-id="${Number(item.id)}" aria-label="Открыть кадр ${Number(item.id)}"><img src="${esc(image)}" loading="lazy" decoding="async" alt="${esc(decision)}: ${esc(item.label)}"></button><div class="body"><div class="card-head"><span class="decision">${decision}</span><time datetime="${esc(item.checked_at)}">${esc(time)}</time></div><div class="label" title="${esc(item.label)}">${esc(item.label)}</div><div class="metrics"><div class="metric"><span>YOLO</span><strong>${percent(item.first_confidence)}</strong></div><div class="metric"><span>CLIP: цель</span><strong>${percent(item.positive_similarity)}</strong></div><div class="metric"><span>CLIP: помеха</span><strong>${percent(item.negative_similarity)}</strong></div><div class="metric"><span>Отрыв</span><strong class="${margin>=0?'margin-positive':'margin-negative'}">${signedPercent(margin)}</strong></div></div><div class="box">Рамка: ${esc(box)}</div></div></article>`;
  }
  function render(){
    const items=filtered(),shown=items.slice(0,visible);
    q('total-count').textContent=report.length;q('accepted-count').textContent=report.filter(x=>x.accepted).length;q('rejected-count').textContent=report.filter(x=>!x.accepted).length;q('shown-count').textContent=`${shown.length} / ${items.length}`;
    q('gallery').innerHTML=shown.map(card).join('');q('empty').classList.toggle('visible',items.length===0);q('load-more').hidden=shown.length>=items.length;
  }
  async function load(){
    q('loading').classList.add('visible');q('error').classList.remove('visible');
    try{const response=await fetch('/api/second-stage-report.json',{cache:'no-store'});if(!response.ok)throw new Error();const data=await response.json();report=Array.isArray(data)?data:[];render();}
    catch(error){q('error').classList.add('visible');}
    finally{q('loading').classList.remove('visible');}
  }
  document.querySelector('.filters').addEventListener('click',event=>{const button=event.target.closest('button[data-filter]');if(!button)return;filter=button.dataset.filter;visible=pageSize;document.querySelectorAll('.filters button').forEach(item=>item.classList.toggle('active',item===button));render();});
  q('load-more').addEventListener('click',()=>{visible+=pageSize;render();});
  q('gallery').addEventListener('click',event=>{const button=event.target.closest('[data-view-id]');if(!button)return;const item=report.find(entry=>Number(entry.id)===Number(button.dataset.viewId));if(!item)return;q('viewer-image').src=safeImage(item.image_url);q('viewer-title').textContent=`${item.accepted?'Принят':'Отброшен'} · ${item.label}`;q('viewer').showModal();});
  q('viewer-close').addEventListener('click',()=>q('viewer').close());q('viewer').addEventListener('click',event=>{if(event.target===q('viewer'))q('viewer').close();});
  load();
</script>
</body>
</html>"""


DASHBOARD_HTML = r"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Детектор бензовозов — live</title>
  <style nonce="__CSP_NONCE__">
    :root { color-scheme:dark; --bg:#061019; --panel:#0d1a25; --panel-hi:#122433; --line:rgba(150,190,215,.16); --line-hi:rgba(150,210,235,.3); --text:#f3f8fb; --muted:#8ca3b3; --cyan:#40d8e8; --amber:#ffbd3d; --green:#4ddd91; --red:#ff6b76; --shadow:0 24px 70px rgba(0,0,0,.34); }
    * { box-sizing:border-box; }
    html { scrollbar-color:#294253 var(--bg); }
    body { margin:0; background:radial-gradient(circle at 12% -10%,rgba(42,117,153,.28),transparent 36%),radial-gradient(circle at 92% 8%,rgba(255,189,61,.08),transparent 25%),linear-gradient(150deg,#081520 0,var(--bg) 46%,#07131c 100%); color:var(--text); font:15px/1.45 Inter,"Segoe UI",Arial,sans-serif; min-height:100vh; }
    body::before { content:""; position:fixed; inset:0; pointer-events:none; opacity:.025; background-image:linear-gradient(rgba(255,255,255,.5) 1px,transparent 1px),linear-gradient(90deg,rgba(255,255,255,.5) 1px,transparent 1px); background-size:32px 32px; }
    main { position:relative; width:min(1580px,100%); margin:auto; padding:22px; }
    header { display:flex; align-items:center; justify-content:space-between; gap:18px; margin-bottom:18px; padding:14px 16px; background:linear-gradient(135deg,rgba(18,36,51,.9),rgba(10,24,35,.78)); border:1px solid var(--line); border-radius:16px; box-shadow:0 12px 40px rgba(0,0,0,.18); backdrop-filter:blur(16px); }
    .brand { display:flex; align-items:center; gap:12px; min-width:0; }
    .brand-mark { display:grid; place-items:center; width:42px; height:42px; flex:0 0 auto; border-radius:12px; color:#071018; font-size:18px; font-weight:900; letter-spacing:-.08em; background:linear-gradient(145deg,var(--amber),#ff8b38); box-shadow:0 7px 24px rgba(255,173,49,.23); }
    .brand-copy { min-width:0; }
    h1 { font-size:clamp(20px,2.5vw,28px); font-weight:700; margin:0; letter-spacing:-.025em; }
    .subtitle { margin:2px 0 0; color:var(--muted); font-size:12px; }
    .header-status { display:flex; align-items:center; justify-content:flex-end; gap:9px; flex-wrap:wrap; }
    .badge { display:inline-flex; align-items:center; min-height:30px; padding:5px 9px; border:1px solid var(--line); border-radius:999px; color:var(--muted); background:rgba(6,16,25,.54); font-size:12px; white-space:nowrap; }
    .version { color:var(--cyan); border-color:rgba(64,216,232,.25); font-variant-numeric:tabular-nums; }
    .temperature { color:var(--text); font-variant-numeric:tabular-nums; }
    .temperature::before { content:""; width:6px; height:6px; margin-right:6px; border-radius:50%; background:var(--green); box-shadow:0 0 8px currentColor; }
    .temperature.warm { color:var(--amber); border-color:rgba(255,189,61,.32); }
    .temperature.hot { color:var(--red); border-color:rgba(255,107,118,.4); }
    .live { display:flex; align-items:center; gap:8px; min-height:30px; padding:5px 10px; border:1px solid var(--line); border-radius:999px; color:var(--muted); background:rgba(6,16,25,.54); font-size:12px; font-weight:700; letter-spacing:.06em; white-space:nowrap; }
    .dot { width:10px; height:10px; border-radius:50%; background:var(--red); box-shadow:0 0 16px currentColor; }
    .dot.ok { background:var(--green); animation:pulse 2s ease-in-out infinite; }
    @keyframes pulse { 50% { opacity:.45; box-shadow:0 0 6px currentColor; } }
    .layout { display:grid; grid-template-columns:minmax(0,1.75fr) minmax(360px,.8fr); gap:18px; align-items:start; }
    .video-shell { position:sticky; top:18px; background:rgba(13,26,37,.9); border:1px solid var(--line); border-radius:18px; overflow:hidden; box-shadow:var(--shadow); }
    .video-wrap { position:relative; aspect-ratio:16/9; background:#020507; display:grid; place-items:center; }
    .video-wrap::after { content:""; position:absolute; inset:0; pointer-events:none; box-shadow:inset 0 0 0 1px rgba(255,255,255,.04),inset 0 -100px 100px -120px rgba(64,216,232,.35); }
    #feed { display:block; width:100%; height:100%; object-fit:contain; }
    #roi-canvas { position:absolute; inset:0; width:100%; height:100%; pointer-events:none; }
    #roi-canvas.editing { pointer-events:auto; cursor:crosshair; }
    .legend { display:flex; gap:18px; flex-wrap:wrap; padding:12px 15px; color:var(--muted); border-top:1px solid var(--line); background:linear-gradient(90deg,rgba(18,36,51,.82),rgba(9,21,31,.82)); font-size:12px; }
    .key { display:flex; align-items:center; gap:7px; }
    .swatch { width:15px; height:4px; border-radius:4px; background:var(--cyan); box-shadow:0 0 10px rgba(64,216,232,.3); }
    .swatch.target { background:var(--amber); }
    .side { display:grid; gap:12px; }
    .side > section { padding:15px; background:linear-gradient(145deg,rgba(18,36,51,.88),rgba(10,23,34,.9)); border:1px solid var(--line); border-radius:14px; box-shadow:0 10px 32px rgba(0,0,0,.15); backdrop-filter:blur(12px); }
    .side > section:hover { border-color:var(--line-hi); }
    .stage-title { display:flex; justify-content:space-between; align-items:baseline; gap:12px; }
    h2 { font-size:11px; text-transform:uppercase; letter-spacing:.13em; font-weight:700; color:var(--muted); margin:0 0 11px; }
    #updated { color:var(--muted); font-size:12px; font-variant-numeric:tabular-nums; }
    #decision { font-size:21px; line-height:1.25; font-weight:700; color:var(--green); letter-spacing:-.02em; }
    #decision.candidate { color:var(--amber); }
    #decision.error { color:var(--red); }
    .pipeline { display:grid; grid-template-columns:repeat(4,1fr); gap:6px; }
    .step { min-width:0; }
    .track { height:5px; border-radius:6px; background:#243746; margin-bottom:7px; overflow:hidden; }
    .track > i { display:block; height:100%; width:0; border-radius:inherit; background:linear-gradient(90deg,#20b9cc,var(--cyan)); box-shadow:0 0 12px rgba(64,216,232,.4); transition:width .25s; }
    .step.on .track > i { width:100%; }
    .step span { display:block; color:var(--muted); font-size:12px; overflow:hidden; text-overflow:ellipsis; }
    .metrics { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:10px; }
    .side > section.metrics { padding:0; background:transparent; border:0; box-shadow:none; backdrop-filter:none; }
    .metric { background:linear-gradient(145deg,rgba(15,31,44,.95),rgba(8,20,30,.95)); border:1px solid var(--line); border-radius:12px; padding:12px; min-width:0; }
    .metric span { display:block; color:var(--muted); font-size:12px; }
    .metric strong { display:block; margin-top:4px; font-size:20px; font-weight:700; overflow:hidden; text-overflow:ellipsis; font-variant-numeric:tabular-nums; }
    .notify-row { display:flex; align-items:center; gap:10px; }
    .notify-row input { width:18px; height:18px; accent-color:var(--green); }
    .notify-state { font-weight:600; }
    .notify-help { display:block; color:var(--muted); font-size:12px; margin-top:7px; }
    .roi-controls { display:flex; gap:7px; flex-wrap:wrap; }
    button { font:inherit; transition:transform .15s,border-color .15s,background .15s; }
    .roi-controls button { border:1px solid var(--line); border-radius:9px; padding:8px 11px; color:var(--text); background:#091722; cursor:pointer; }
    .roi-controls button:hover:not(:disabled) { border-color:var(--cyan); transform:translateY(-1px); }
    .roi-controls button:disabled { opacity:.45; cursor:default; }
    .roi-status { display:block; margin-top:8px; color:var(--cyan); font-weight:600; }
    .roi-help { display:block; color:var(--muted); font-size:12px; margin-top:5px; }
    .mode-controls { display:flex; gap:7px; flex-wrap:wrap; }
    .mode-controls { padding:3px; border:1px solid var(--line); border-radius:11px; background:#08141e; }
    .mode-controls button { flex:1; border:0; border-radius:8px; padding:8px 10px; color:var(--muted); background:transparent; cursor:pointer; }
    .mode-controls button.active { color:#071018; background:linear-gradient(135deg,var(--cyan),#8deaf3); font-weight:700; box-shadow:0 6px 18px rgba(64,216,232,.17); }
    .mode-controls button:disabled { opacity:.55; cursor:wait; }
    .mode-status { display:block; margin-top:8px; color:var(--cyan); font-weight:600; }
    .mode-help { display:block; color:var(--muted); font-size:12px; margin-top:5px; }
    .confirm { display:flex; align-items:center; gap:10px; }
    .confirm-track { flex:1; height:7px; border-radius:8px; background:#263747; overflow:hidden; }
    #confirm-bar { height:100%; width:0; background:var(--amber); transition:width .25s; }
    #objects { display:grid; gap:7px; min-height:38px; }
    .object { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:10px; padding:10px 11px; background:#081722; border:1px solid var(--line); border-left:3px solid var(--cyan); border-radius:9px; }
    .object.target { border-left-color:var(--amber); }
    .object small { color:var(--muted); }
    .empty { color:var(--muted); padding:5px 0; }
    .classes { display:flex; flex-wrap:wrap; gap:6px; }
    .class-name { background:#081722; border:1px solid var(--line); color:var(--muted); padding:4px 7px; border-radius:7px; font-size:11px; }
    .history { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:8px; }
    .check { overflow:hidden; background:#081722; border:1px solid var(--line); border-radius:10px; }
    .check.target { border-color:var(--amber); }
    .check.rejected { border-color:#6b3740; }
    .check.accepted { border-color:rgba(77,221,145,.65); }
    .check img { display:block; width:100%; aspect-ratio:16/9; object-fit:cover; background:#020507; }
    .check div { padding:7px; min-width:0; }
    .check strong,.check small { display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
    .check small { color:var(--muted); font-size:11px; }
    .report-actions { display:flex; align-items:center; gap:7px; }
    .report-link { color:var(--muted); font-size:11px; text-decoration:none; }
    .report-link:hover { text-decoration:underline; }
    .report-button { display:inline-flex; align-items:center; justify-content:center; min-height:30px; padding:5px 9px; border:1px solid rgba(64,216,232,.32); border-radius:9px; color:var(--cyan); background:rgba(64,216,232,.08); font-size:11px; font-weight:700; text-decoration:none; }
    .report-button:hover { background:rgba(64,216,232,.15); }
    footer { display:flex; justify-content:space-between; gap:12px; flex-wrap:wrap; color:var(--muted); font-size:12px; margin-top:16px; padding:0 3px; }
    @media (max-width:980px) { main{padding:12px}.layout{grid-template-columns:1fr}.video-shell{position:relative;top:auto}.side{grid-template-columns:repeat(2,minmax(0,1fr))}.side>section:first-child,.side>section.metrics,.side>section:has(.history){grid-column:1/-1} }
    @media (max-width:640px) { header{align-items:flex-start}.subtitle{display:none}.header-status{gap:6px}.badge{display:none}.side{grid-template-columns:1fr}.side>section{grid-column:auto!important}.pipeline{grid-template-columns:repeat(2,1fr)}.history{grid-template-columns:repeat(2,minmax(0,1fr))} }
  </style>
</head>
<body>
<main>
  <header>
    <div class="brand"><div class="brand-mark">TW</div><div class="brand-copy"><h1>Детектор бензовозов</h1><p class="subtitle">Локальный мониторинг видеопотока и Telegram-оповещения</p></div></div>
    <div class="header-status"><a class="report-button" href="/users">Пользователи</a><span id="cpu-temperature" class="badge temperature" hidden>CPU —</span><span id="gpu-temperature" class="badge temperature" hidden>GPU —</span><span id="mode-badge" class="badge">Рабочий режим</span><span id="app-version" class="badge version">v__APP_VERSION__</span><div class="live"><i id="live-dot" class="dot"></i><span id="connection">Подключение…</span></div></div>
  </header>
  <div class="layout">
    <section class="video-shell" aria-label="Обрабатываемый видеопоток">
      <div class="video-wrap"><img id="feed" src="/stream.mjpg" alt="Кадр камеры с результатами распознавания"><canvas id="roi-canvas" aria-label="Редактор зоны определения"></canvas></div>
      <div class="legend"><span class="key"><i class="swatch target"></i><span id="target-legend">цель — бензовоз</span></span><span>Вспомогательные классы скрыты</span></div>
    </section>
    <aside class="side">
      <section>
        <div class="stage-title"><h2>Решение модели</h2><span id="updated">—</span></div>
        <div id="decision">Запуск…</div>
      </section>
      <section>
        <h2>Конвейер</h2>
        <div class="pipeline">
          <div id="step-camera" class="step"><div class="track"><i></i></div><span>Камера</span></div>
          <div id="step-model" class="step"><div class="track"><i></i></div><span>Нейросеть</span></div>
          <div id="step-decision" class="step"><div class="track"><i></i></div><span>Решение</span></div>
          <div id="step-telegram" class="step"><div class="track"><i></i></div><span>Telegram</span></div>
        </div>
      </section>
      <section class="metrics" aria-live="polite">
        <div class="metric"><span>Обработка кадра</span><strong id="latency">—</strong></div>
        <div class="metric"><span>Размер кадра</span><strong id="resolution">—</strong></div>
        <div class="metric"><span>Получатели</span><strong id="subscribers">—</strong></div>
        <div class="metric"><span>Отправлено тревог</span><strong id="alerts">0</strong></div>
        <div class="metric"><span>Кандидатов с запуска</span><strong id="candidates">0</strong></div>
        <div class="metric"><span>Отброшено с запуска</span><strong id="rejected">0</strong></div>
      </section>
      <section>
        <h2>Фильтры текущего кадра</h2>
        <div id="filter-breakdown" class="classes"><span class="class-name">нет отбрасываний</span></div>
      </section>
      <section>
        <h2>Последние проверки</h2>
        <div id="check-history" class="history"><div class="empty">История пока пуста</div></div>
      </section>
      <section>
        <div class="stage-title"><h2>Отчёт второго слоя · 48 часов</h2><div class="report-actions"><a class="report-button" href="/second-stage-report">Все кадры</a><a class="report-link" href="/api/second-stage-report.json" target="_blank" rel="noopener">JSON</a></div></div>
        <div id="second-stage-report" class="history"><div class="empty">Проверок второго слоя пока нет</div></div>
      </section>
      <section>
        <h2>Уведомления Telegram</h2>
        <label class="notify-row"><input id="notifications-toggle" type="checkbox"><span id="notifications-state" class="notify-state">Выключены</span></label>
        <span class="notify-help">Распознавание продолжается всегда; переключатель управляет только отправкой сообщений.</span>
      </section>
      <section>
        <h2>Режим распознавания</h2>
        <div class="mode-controls"><button id="mode-work" type="button">Рабочий</button><button id="mode-test" type="button">Тестовый</button></div>
        <span id="mode-status" class="mode-status">Рабочий — бензовозы</span>
        <span class="mode-help">Тестовый режим ищет легковые автомобили. Переключение меняет классы модели сразу, без перезапуска.</span>
      </section>
      <section>
        <h2>Зона определения</h2>
        <div class="roi-controls"><button id="roi-edit" type="button">Нарисовать зону</button><button id="roi-clear" type="button" disabled>Очистить</button><button id="roi-apply" type="button" disabled>Применить</button></div>
        <span id="roi-status" class="roi-status">Весь кадр</span>
        <span class="roi-help">Нажмите «Нарисовать зону», затем отметьте на видео минимум три вершины. Объекты вне полигона не обводятся и не вызывают тревогу.</span>
      </section>
      <section>
        <h2>Готовность тревоги</h2>
        <div class="confirm"><div class="confirm-track"><div id="confirm-bar"></div></div><strong id="confirm-text">0/1</strong></div>
        <span class="notify-help">Одного объекта, прошедшего оба слоя проверки, достаточно для отправки.</span>
      </section>
      <section>
        <h2>Объекты текущего кадра</h2>
        <div id="objects"><div class="empty">Пока ничего не найдено</div></div>
      </section>
      <section>
        <h2>Внутренние классы модели</h2>
        <div id="classes" class="classes"></div>
      </section>
    </aside>
  </div>
  <footer><span><span id="camera-name">Камера</span> · <span id="compute-device">вычислитель определяется…</span> · <span id="analysis-rate">частота анализа определяется…</span></span><span>Данные обрабатываются локально · Tanker Watch <span id="footer-version">v__APP_VERSION__</span></span></footer>
</main>
<script nonce="__CSP_NONCE__">
  const q = id => document.getElementById(id);
  const csrfToken = '__CSRF_TOKEN__';
  const esc = value => String(value).replace(/[&<>'"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
  function step(id,on){ q(id).classList.toggle('on',Boolean(on)); }
  const roiCanvas=q('roi-canvas'), roiContext=roiCanvas.getContext('2d');
  let roiPoints=[], roiDraft=[], roiEditing=false;
  const modeTitles={work:'Рабочий — бензовозы',test:'Тестовый — легковые автомобили'};
  const filterTitles={
    rejected_outside_roi:'вне зоны', rejected_invalid_box:'битая рамка',
    rejected_small_area:'малая площадь', rejected_target_too_small:'малая цель для сцены',
    rejected_small_dimensions:'малые стороны', rejected_target_too_narrow:'цель слишком узкая',
    rejected_aspect_ratio:'аномальные пропорции', rejected_not_elongated:'недостаточно длинный',
    rejected_small_low_confidence:'малый и неуверенный', rejected_edge_clipped:'обрезан краем',
    rejected_low_contrast:'низкий контраст', rejected_blurry:'размытый',
    rejected_second_stage:'не подтверждён 2-м слоем',
    second_stage_errors:'ошибка 2-го слоя',
    suppressed_overlaps:'дубликат рамки'
  };
  let pendingMode=null;
  let historyKey='';
  let secondReportKey='';
  function renderTemperature(id,label,value){
    const node=q(id), temperature=Number(value), available=Number.isFinite(temperature);
    node.hidden=!available;
    if(!available) return;
    node.textContent=`${label} ${Math.round(temperature)} °C`;
    node.classList.toggle('warm',temperature>=75 && temperature<85);
    node.classList.toggle('hot',temperature>=85);
  }
  function imageGeometry(){
    const feed=q('feed'), rect=feed.getBoundingClientRect();
    const naturalWidth=feed.naturalWidth || rect.width, naturalHeight=feed.naturalHeight || rect.height;
    const scale=Math.min(rect.width/naturalWidth,rect.height/naturalHeight);
    return {rect,left:(rect.width-naturalWidth*scale)/2,top:(rect.height-naturalHeight*scale)/2,width:naturalWidth*scale,height:naturalHeight*scale};
  }
  function drawRoi(){
    const rect=roiCanvas.getBoundingClientRect(), geometry=imageGeometry();
    const ratio=window.devicePixelRatio||1;
    roiContext.setTransform(ratio,0,0,ratio,0,0); roiContext.clearRect(0,0,rect.width,rect.height);
    const points=roiEditing ? roiDraft : roiPoints;
    if(!points.length) return;
    const canvasRect=roiCanvas.getBoundingClientRect();
    const offsetX=geometry.rect.left-canvasRect.left+geometry.left, offsetY=geometry.rect.top-canvasRect.top+geometry.top;
    const pixels=points.map(p=>[offsetX+p[0]*geometry.width,offsetY+p[1]*geometry.height]);
    roiContext.beginPath(); roiContext.moveTo(pixels[0][0],pixels[0][1]);
    pixels.slice(1).forEach(p=>roiContext.lineTo(p[0],p[1]));
    if(points.length>=3){ roiContext.closePath(); roiContext.fillStyle='rgba(52,213,231,.15)'; roiContext.fill(); }
    roiContext.strokeStyle='#34d5e7'; roiContext.lineWidth=2; roiContext.stroke();
    pixels.forEach(p=>{ roiContext.beginPath(); roiContext.arc(p[0],p[1],5,0,Math.PI*2); roiContext.fillStyle='#ffc247'; roiContext.fill(); });
  }
  function resizeRoiCanvas(){
    const rect=roiCanvas.getBoundingClientRect(), ratio=window.devicePixelRatio||1;
    roiCanvas.width=Math.max(1,Math.round(rect.width*ratio)); roiCanvas.height=Math.max(1,Math.round(rect.height*ratio)); drawRoi();
  }
  function updateRoiControls(){
    q('roi-canvas').classList.toggle('editing',roiEditing);
    q('roi-edit').textContent=roiEditing ? 'Отменить' : 'Нарисовать зону';
    q('roi-clear').disabled=!roiEditing || roiDraft.length===0;
    q('roi-apply').disabled=!roiEditing || (roiDraft.length>0 && roiDraft.length<3);
    q('roi-status').textContent=roiEditing ? `${roiDraft.length} вершин — добавляйте точки на видео` : (roiPoints.length ? `${roiPoints.length} вершин` : 'Весь кадр');
  }
  function pointFromEvent(event){
    const geometry=imageGeometry();
    const x=(event.clientX-geometry.rect.left-geometry.left)/geometry.width, y=(event.clientY-geometry.rect.top-geometry.top)/geometry.height;
    if(x<0 || x>1 || y<0 || y>1) return null;
    return [Number(x.toFixed(5)),Number(y.toFixed(5))];
  }
  function render(data){
    q('live-dot').classList.add('ok'); q('connection').textContent='LIVE';
    q('camera-name').textContent=data.camera_name;
    q('compute-device').textContent=data.compute_device ? `Вычисления: ${data.compute_device}` : 'вычислитель определяется…';
    q('analysis-rate').textContent=data.analysis_interval_seconds ? `Анализ: ${Math.round(1/data.analysis_interval_seconds)} кадр/с` : 'частота анализа определяется…';
    q('app-version').textContent=`v${data.app_version || '__APP_VERSION__'}`;
    q('footer-version').textContent=`v${data.app_version || '__APP_VERSION__'}`;
    renderTemperature('cpu-temperature','CPU',data.cpu_temperature_c);
    renderTemperature('gpu-temperature','GPU',data.gpu_temperature_c);
    q('decision').textContent=data.decision;
    q('decision').className=data.error ? 'error' : (data.target_count ? 'candidate' : '');
    q('latency').textContent=data.inference_ms == null ? '—' : `${Math.round(data.inference_ms)} мс`;
    q('resolution').textContent=data.width ? `${data.width}×${data.height}` : '—';
    q('subscribers').textContent=data.subscribers;
    q('alerts').textContent=data.alert_count;
    const frameFilters=data.filter_metrics || {}, totals=data.filter_totals || frameFilters;
    q('candidates').textContent=totals.raw_candidates ?? 0;
    q('rejected').textContent=totals.rejected_total ?? 0;
    const rejected=Object.entries(filterTitles).filter(([key])=>(frameFilters[key]||0)>0);
    q('filter-breakdown').innerHTML=rejected.length
      ? rejected.map(([key,title])=>`<span class="class-name">${esc(title)}: ${frameFilters[key]}</span>`).join('')
      : '<span class="class-name">нет отбрасываний</span>';
    const history=data.recent_checks || [], nextHistoryKey=history.map(item=>item.id).join(',');
    if(nextHistoryKey!==historyKey){
      historyKey=nextHistoryKey;
      q('check-history').innerHTML=history.length ? history.map(item=>{
        const state=item.decision==='target'?'принят':(item.decision==='context'?'контроль':'отброшен');
        const secondary=item.secondary_margin == null ? '' : ` · CLIP ${item.secondary_margin>=0?'+':''}${Math.round(item.secondary_margin*100)}%`;
        return `<article class="check ${esc(item.decision)}"><img src="${esc(item.image_url)}" alt="Фрагмент проверки"><div><strong>${esc(state)} · ${Math.round(item.confidence*100)}%</strong><small>${esc(item.label)}</small><small>${esc(item.reason)} · ${Number(item.aspect_ratio).toFixed(1)}×${secondary}</small></div></article>`;
      }).join('') : '<div class="empty">История пока пуста</div>';
    }
    const secondReport=data.second_stage_report || [], nextSecondReportKey=secondReport.map(item=>item.id).join(',');
    if(nextSecondReportKey!==secondReportKey){
      secondReportKey=nextSecondReportKey;
      q('second-stage-report').innerHTML=secondReport.length ? secondReport.map(item=>{
        const state=item.accepted?'принят':'отброшен';
        const when=new Date(item.checked_at).toLocaleString('ru-RU');
        return `<article class="check ${item.accepted?'accepted':'rejected'}"><img src="${esc(item.image_url)}" alt="Кадр отчёта второго слоя"><div><strong>${esc(state)} · YOLO ${Math.round(item.first_confidence*100)}%</strong><small>${esc(item.label)}</small><small>${esc(when)} · CLIP ${item.margin>=0?'+':''}${Math.round(item.margin*100)}%</small></div></article>`;
      }).join('') : '<div class="empty">Проверок второго слоя пока нет</div>';
    }
    const notifications = q('notifications-toggle');
    if (document.activeElement !== notifications) notifications.checked = Boolean(data.notifications_enabled);
    q('notifications-state').textContent = data.notifications_enabled ? 'Включены' : 'Выключены';
  q('target-legend').textContent = data.mode === 'test' ? 'цель — легковой автомобиль' : 'цель — бензовоз';
    if (pendingMode === null) {
      const mode=data.mode || 'work';
      q('mode-work').classList.toggle('active',mode==='work');
      q('mode-test').classList.toggle('active',mode==='test');
      q('mode-status').textContent=modeTitles[mode] || modeTitles.work;
      q('mode-badge').textContent=mode==='test' ? 'Тестовый режим' : 'Рабочий режим';
    }
    if (!roiEditing) { roiPoints = data.roi_polygon || []; roiDraft = roiPoints.slice(); }
    drawRoi(); updateRoiControls();
    const total=Math.max(1,data.required_hits), hits=Math.min(total,data.hit_streak);
    q('confirm-bar').style.width=`${hits/total*100}%`; q('confirm-text').textContent=`${hits}/${total}`;
    step('step-camera',data.camera_online); step('step-model',data.model_ready);
    step('step-decision',data.last_frame_at!=null); step('step-telegram',data.telegram_ready);
    q('updated').textContent=data.last_frame_at ? new Date(data.last_frame_at).toLocaleTimeString('ru-RU') : '—';
    q('classes').innerHTML=data.search_classes.map(x=>`<span class="class-name">${esc(x)}</span>`).join('');
    q('objects').innerHTML=data.objects.length ? data.objects.map(o=>{
      const geometry=o.area_ratio == null ? '' : ` · площадь ${(o.area_ratio*100).toFixed(2)}% · длина ${Number(o.aspect_ratio).toFixed(1)}×`;
      const quality=o.quality_score == null ? '' : ` · качество ${Math.round(o.quality_score*100)}%`;
      const secondary=o.secondary_margin == null ? '' : ` · CLIP ${o.secondary_margin>=0?'+':''}${Math.round(o.secondary_margin*100)}%`;
      const note=(o.target ? 'целевая машина' : 'контрольный класс')+geometry+quality+secondary;
      return `<div class="object ${o.target?'target':''}"><div><strong>${esc(o.label)}</strong><br><small>${note}</small></div><strong>${Math.round(o.confidence*100)}%</strong></div>`;
    }).join('') : '<div class="empty">Объекты заданных классов не найдены</div>';
  }
  async function saveRoi(){
    const apply=q('roi-apply'); apply.disabled=true;
    try {
      const polygon=roiDraft.length ? roiDraft : null;
      const r=await fetch('/api/roi',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrfToken},body:JSON.stringify({polygon})});
      if(!r.ok) throw new Error();
      const data=await r.json(); roiPoints=data.roi_polygon || []; roiDraft=roiPoints.slice(); roiEditing=false; render(data);
    } catch(e) { q('roi-status').textContent='Не удалось применить зону'; updateRoiControls(); }
  }
  q('roi-canvas').addEventListener('click', event => { if(!roiEditing) return; const point=pointFromEvent(event); if(point){ roiDraft.push(point); drawRoi(); updateRoiControls(); } });
  q('roi-edit').addEventListener('click', () => {
    roiEditing=!roiEditing;
    if(roiEditing) roiDraft=roiPoints.slice(); else roiDraft=roiPoints.slice();
    drawRoi(); updateRoiControls();
  });
  q('roi-clear').addEventListener('click', () => { roiDraft=[]; drawRoi(); updateRoiControls(); });
  q('roi-apply').addEventListener('click', saveRoi);
  q('feed').addEventListener('load', resizeRoiCanvas);
  window.addEventListener('resize', resizeRoiCanvas);
  function updateModeButtons(mode){
    q('mode-work').classList.toggle('active',mode==='work');
    q('mode-test').classList.toggle('active',mode==='test');
    q('mode-work').disabled=true; q('mode-test').disabled=true;
    q('mode-status').textContent=modeTitles[mode] || modeTitles.work;
  }
  async function setMode(mode){
    if(pendingMode!==null) return;
    pendingMode=mode; updateModeButtons(mode);
    try {
      const r=await fetch('/api/mode',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrfToken},body:JSON.stringify({mode})});
      if(!r.ok) throw new Error();
      const data=await r.json(); pendingMode=null; render(data);
    } catch(e) {
      pendingMode=null; q('mode-status').textContent='Не удалось переключить режим'; poll();
    } finally { q('mode-work').disabled=false; q('mode-test').disabled=false; }
  }
  q('mode-work').addEventListener('click',()=>setMode('work'));
  q('mode-test').addEventListener('click',()=>setMode('test'));
  async function setNotifications(enabled){
    const toggle=q('notifications-toggle');
    toggle.disabled=true;
    try {
      const r=await fetch('/api/notifications',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrfToken},body:JSON.stringify({enabled})});
      if(!r.ok) throw new Error();
      render(await r.json());
    } catch(e) {
      toggle.checked=!enabled;
      q('notifications-state').textContent='Ошибка переключения';
    } finally { toggle.disabled=false; }
  }
  q('notifications-toggle').addEventListener('change', e => setNotifications(e.target.checked));
  async function poll(){
    try { const r=await fetch('/api/status',{cache:'no-store'}); if(!r.ok) throw new Error(); render(await r.json()); }
    catch(e){ q('live-dot').classList.remove('ok'); q('connection').textContent='Нет связи'; q('decision').textContent='Монитор недоступен'; q('decision').className='error'; }
  }
  poll(); setInterval(poll,700);
</script>
</body>
</html>
"""


class DashboardState:
    def __init__(
        self,
        *,
        camera_name: str,
        search_classes: tuple[str, ...],
        required_hits: int,
        telegram_ready: bool,
        subscribers: int,
        notifications_enabled: bool = True,
        roi_polygon: Polygon | None = None,
        roi_path: Path | None = None,
        mode: str = WORK_MODE,
        history_limit: int = 12,
        second_stage_report_store: SecondStageReportStore | None = None,
    ) -> None:
        if mode not in VALID_MODES:
            raise ValueError("mode must be 'work' or 'test'")
        self._roi_path = roi_path
        self._second_stage_report_store = second_stage_report_store
        normalized_polygon = normalize_polygon(roi_polygon)
        if normalized_polygon is None and roi_path is not None:
            normalized_polygon = load_polygon(roi_path)
        self._condition = threading.Condition()
        self._frame: bytes | None = None
        self._frame_version = 0
        self._roi_polygon = normalized_polygon
        self._mode = mode
        self._check_sequence = 0
        self._check_history: deque[tuple[int, bytes, dict[str, Any]]] = deque(
            maxlen=max(1, history_limit)
        )
        self._status: dict[str, Any] = {
            "app_version": __version__,
            "cpu_temperature_c": None,
            "gpu_temperature_c": None,
            "temperature_sensor_age_seconds": None,
            "compute_device": None,
            "analysis_interval_seconds": None,
            "camera_name": camera_name,
            "search_classes": list(search_classes),
            "required_hits": required_hits,
            "telegram_ready": telegram_ready,
            "subscribers": subscribers,
            "notifications_enabled": notifications_enabled,
            "mode": mode,
            "roi_polygon": [list(point) for point in normalized_polygon] if normalized_polygon else None,
            "camera_online": False,
            "model_ready": False,
            "decision": "Загрузка модели…",
            "error": None,
            "inference_ms": None,
            "width": None,
            "height": None,
            "hit_streak": 0,
            "target_count": 0,
            "alert_count": 0,
            "last_frame_at": None,
            "objects": [],
            "filter_metrics": {"raw_candidates": 0, "accepted": 0, "rejected_total": 0},
            "filter_totals": {"raw_candidates": 0, "accepted": 0, "rejected_total": 0},
            "confirmation_metrics": None,
            "recent_checks": [],
            "second_stage_report": (
                second_stage_report_store.recent(history_limit)
                if second_stage_report_store is not None
                else []
            ),
        }

    def update(self, **values: Any) -> None:
        with self._condition:
            self._status.update(values)

    @property
    def notifications_enabled(self) -> bool:
        with self._condition:
            return bool(self._status["notifications_enabled"])

    def set_notifications_enabled(self, enabled: bool) -> None:
        with self._condition:
            self._status["notifications_enabled"] = bool(enabled)

    @property
    def roi_polygon(self) -> Polygon | None:
        with self._condition:
            return self._roi_polygon

    def set_roi_polygon(self, polygon: object) -> None:
        normalized_polygon = normalize_polygon(polygon)
        with self._condition:
            self._roi_polygon = normalized_polygon
            self._status["roi_polygon"] = (
                [list(point) for point in normalized_polygon] if normalized_polygon else None
            )
        if self._roi_path is not None:
            save_polygon(self._roi_path, normalized_polygon)

    @property
    def mode(self) -> str:
        with self._condition:
            return self._mode

    def set_mode(self, mode: str) -> None:
        if mode not in VALID_MODES:
            raise ValueError("mode must be 'work' or 'test'")
        with self._condition:
            self._mode = mode
            self._status["mode"] = mode

    def publish_frame(self, jpeg: bytes, **values: Any) -> None:
        with self._condition:
            self._status.update(values)
            self._status["last_frame_at"] = datetime.now().astimezone().isoformat()
            self._frame = jpeg
            self._frame_version += 1
            self._condition.notify_all()

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            return deepcopy(self._status)

    def record_checks(self, checks: list[tuple[bytes, dict[str, Any]]]) -> None:
        """Append bounded in-memory candidate thumbnails and public metadata."""
        with self._condition:
            for jpeg, metadata in checks:
                self._check_sequence += 1
                check_id = self._check_sequence
                public = deepcopy(metadata)
                public["id"] = check_id
                public["image_url"] = f"/api/checks/{check_id}.jpg"
                public["checked_at"] = datetime.now().astimezone().isoformat()
                self._check_history.appendleft((check_id, bytes(jpeg), public))
            self._status["recent_checks"] = [
                deepcopy(metadata) for _, _, metadata in self._check_history
            ]

    def check_image(self, check_id: int) -> bytes | None:
        with self._condition:
            for stored_id, jpeg, _ in self._check_history:
                if stored_id == check_id:
                    return jpeg
        return None

    def refresh_second_stage_report(self, limit: int = 12) -> None:
        if self._second_stage_report_store is None:
            return
        report = self._second_stage_report_store.recent(limit)
        with self._condition:
            self._status["second_stage_report"] = report

    def second_stage_report(self, limit: int = 100) -> list[dict[str, object]]:
        if self._second_stage_report_store is None:
            return []
        return self._second_stage_report_store.recent(limit)

    def second_stage_report_image(self, report_id: int) -> bytes | None:
        if self._second_stage_report_store is None:
            return None
        return self._second_stage_report_store.image(report_id)

    def wait_for_frame(self, after_version: int, timeout: float = 10.0) -> tuple[int, bytes | None]:
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._frame_version <= after_version:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(remaining)
            return self._frame_version, self._frame


class _DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, *args: object, **kwargs: object) -> None:
        self._connection_slots = threading.BoundedSemaphore(MAX_DASHBOARD_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def process_request(self, request: object, client_address: object) -> None:
        if not self._connection_slots.acquire(blocking=False):
            self.shutdown_request(request)  # type: ignore[arg-type]
            return
        try:
            super().process_request(request, client_address)  # type: ignore[arg-type]
        except BaseException:
            self._connection_slots.release()
            raise

    def process_request_thread(self, request: object, client_address: object) -> None:
        try:
            super().process_request_thread(request, client_address)  # type: ignore[arg-type]
        finally:
            self._connection_slots.release()


class DashboardServer:
    def __init__(
        self,
        host: str,
        port: int,
        state: DashboardState,
        *,
        access_token: str | None = None,
        allowed_networks: tuple[str, ...] = ("127.0.0.1/32", "::1/128"),
        session_hours: float = 12.0,
        subscriber_store: SubscriberStore | None = None,
    ) -> None:
        self.state = state
        access = DashboardAccessController(
            access_token=access_token,
            allowed_networks=allowed_networks,
            session_hours=session_hours,
        )
        handler = self._handler_class(state, access, subscriber_store)
        self._server = _DashboardHTTPServer((host, port), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="dashboard", daemon=True)

    @staticmethod
    def _handler_class(
        state: DashboardState,
        access: DashboardAccessController,
        subscriber_store: SubscriberStore | None,
    ) -> type[BaseHTTPRequestHandler]:
        class Handler(BaseHTTPRequestHandler):
            server_version = "TankerWatch"
            sys_version = ""

            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(10)

            def log_message(self, *_: object) -> None:
                return

            @property
            def _client_address(self) -> str:
                return str(self.client_address[0])

            def _headers(
                self,
                status: HTTPStatus,
                content_type: str,
                length: int | None = None,
                *,
                nonce: str | None = None,
                extra: tuple[tuple[str, str], ...] = (),
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("Cross-Origin-Opener-Policy", "same-origin")
                nonce_policy = f"'nonce-{nonce}'" if nonce else "'none'"
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; img-src 'self'; connect-src 'self'; "
                    f"style-src {nonce_policy}; script-src {nonce_policy}; "
                    "base-uri 'none'; form-action 'self'; "
                    "frame-ancestors 'none'; object-src 'none'",
                )
                for name, value in extra:
                    self.send_header(name, value)
                if length is not None:
                    self.send_header("Content-Length", str(length))
                self.end_headers()

            def _guard_client(self) -> bool:
                if not access.client_allowed(self._client_address):
                    self._headers(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", 0)
                    return False
                if not access.request_allowed(self._client_address):
                    self._headers(HTTPStatus.TOO_MANY_REQUESTS, "text/plain; charset=utf-8", 0)
                    return False
                return True

            def _csrf_token(self) -> str | None:
                return access.authenticate(self.headers.get("Cookie"), self._client_address)

            def _login_page(self, *, failed: bool = False) -> None:
                error = (
                    '<p class="error">Вход не выполнен. Проверьте токен или повторите позже.</p>'
                    if failed
                    else ""
                )
                nonce = secrets.token_urlsafe(18)
                payload = (
                    LOGIN_HTML.replace("__LOGIN_ERROR__", error)
                    .replace("__CSP_NONCE__", nonce)
                    .encode("utf-8")
                )
                self._headers(
                    HTTPStatus.UNAUTHORIZED if failed else HTTPStatus.OK,
                    "text/html; charset=utf-8",
                    len(payload),
                    nonce=nonce,
                )
                self.wfile.write(payload)

            def _require_session(self, *, redirect: bool = False) -> str | None:
                csrf_token = self._csrf_token()
                if csrf_token is not None:
                    return csrf_token
                if redirect:
                    self._headers(
                        HTTPStatus.SEE_OTHER,
                        "text/plain; charset=utf-8",
                        0,
                        extra=(("Location", "/login"),),
                    )
                else:
                    self._headers(HTTPStatus.UNAUTHORIZED, "text/plain; charset=utf-8", 0)
                return None

            def _same_origin(self) -> bool:
                if not access.enabled:
                    return True
                source = self.headers.get("Origin")
                if source is None:
                    referer = self.headers.get("Referer")
                    if referer:
                        parts = urlsplit(referer)
                        source = f"{parts.scheme}://{parts.netloc}"
                if not source:
                    return False
                parts = urlsplit(source)
                return (
                    parts.scheme == "http"
                    and parts.username is None
                    and parts.password is None
                    and parts.netloc.casefold() == self.headers.get("Host", "").casefold()
                )

            def _read_body(self, maximum: int, expected_content_type: str) -> bytes | None:
                try:
                    length = int(self.headers.get("Content-Length", "-1"))
                except ValueError:
                    length = -1
                if length < 0 or length > maximum:
                    self.close_connection = True
                    self._headers(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "text/plain; charset=utf-8", 0)
                    return None
                try:
                    body = self.rfile.read(length)
                except (OSError, TimeoutError):
                    self.close_connection = True
                    return None
                if len(body) != length:
                    self.close_connection = True
                    return None
                content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().casefold()
                if content_type != expected_content_type:
                    self._headers(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "text/plain; charset=utf-8", 0)
                    return None
                return body

            def _send_json(self, value: object, status: HTTPStatus = HTTPStatus.OK) -> None:
                payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
                self._headers(status, "application/json; charset=utf-8", len(payload))
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                if not self._guard_client():
                    return
                path = urlsplit(self.path).path
                if path == "/login":
                    if self._csrf_token() is not None:
                        self._headers(
                            HTTPStatus.SEE_OTHER,
                            "text/plain; charset=utf-8",
                            0,
                            extra=(("Location", "/"),),
                        )
                    else:
                        self._login_page()
                    return
                csrf_token = self._require_session(redirect=path == "/")
                if csrf_token is None:
                    return
                if path == "/":
                    nonce = secrets.token_urlsafe(18)
                    payload = (
                        DASHBOARD_HTML.replace("__APP_VERSION__", __version__)
                        .replace("__CSRF_TOKEN__", csrf_token)
                        .replace("__CSP_NONCE__", nonce)
                        .encode("utf-8")
                    )
                    self._headers(
                        HTTPStatus.OK,
                        "text/html; charset=utf-8",
                        len(payload),
                        nonce=nonce,
                    )
                    self.wfile.write(payload)
                    return
                if path == "/second-stage-report":
                    nonce = secrets.token_urlsafe(18)
                    payload = (
                        REPORT_HTML.replace("__APP_VERSION__", __version__)
                        .replace("__CSP_NONCE__", nonce)
                        .encode("utf-8")
                    )
                    self._headers(
                        HTTPStatus.OK,
                        "text/html; charset=utf-8",
                        len(payload),
                        nonce=nonce,
                    )
                    self.wfile.write(payload)
                    return
                if path == "/users":
                    if subscriber_store is None:
                        self._headers(HTTPStatus.SERVICE_UNAVAILABLE, "text/plain; charset=utf-8", 0)
                        return
                    nonce = secrets.token_urlsafe(18)
                    payload = (
                        USERS_HTML.replace("__APP_VERSION__", __version__)
                        .replace("__CSRF_TOKEN__", csrf_token)
                        .replace("__CSP_NONCE__", nonce)
                        .encode("utf-8")
                    )
                    self._headers(
                        HTTPStatus.OK,
                        "text/html; charset=utf-8",
                        len(payload),
                        nonce=nonce,
                    )
                    self.wfile.write(payload)
                    return
                if path == "/api/status":
                    payload = json.dumps(state.snapshot(), ensure_ascii=False).encode("utf-8")
                    self._headers(HTTPStatus.OK, "application/json; charset=utf-8", len(payload))
                    self.wfile.write(payload)
                    return
                if path == "/api/users":
                    if subscriber_store is None:
                        self._send_json(
                            {"error": "Telegram отключён"},
                            HTTPStatus.SERVICE_UNAVAILABLE,
                        )
                        return
                    self._send_json(
                        {
                            "users": subscriber_store.admin_users(),
                            "codes": subscriber_store.invitation_codes(),
                        }
                    )
                    return
                if path.startswith("/api/checks/") and path.endswith(".jpg"):
                    try:
                        check_id = int(path.removeprefix("/api/checks/").removesuffix(".jpg"))
                    except ValueError:
                        check_id = -1
                    payload = state.check_image(check_id)
                    if payload is None:
                        self._headers(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", 0)
                    else:
                        self._headers(HTTPStatus.OK, "image/jpeg", len(payload))
                        self.wfile.write(payload)
                    return
                if path == "/api/second-stage-report.json":
                    payload = json.dumps(
                        state.second_stage_report(2000),
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self._headers(HTTPStatus.OK, "application/json; charset=utf-8", len(payload))
                    self.wfile.write(payload)
                    return
                if path.startswith("/api/second-stage-report/") and path.endswith(".jpg"):
                    try:
                        report_id = int(
                            path.removeprefix("/api/second-stage-report/").removesuffix(".jpg")
                        )
                    except ValueError:
                        report_id = -1
                    payload = state.second_stage_report_image(report_id)
                    if payload is None:
                        self._headers(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", 0)
                    else:
                        self._headers(HTTPStatus.OK, "image/jpeg", len(payload))
                        self.wfile.write(payload)
                    return
                if path == "/stream.mjpg":
                    if not access.acquire_stream():
                        self._headers(HTTPStatus.TOO_MANY_REQUESTS, "text/plain; charset=utf-8", 0)
                        return
                    self._headers(HTTPStatus.OK, "multipart/x-mixed-replace; boundary=frame")
                    version = -1
                    try:
                        while True:
                            version, jpeg = state.wait_for_frame(version)
                            if jpeg is None:
                                continue
                            self.wfile.write(
                                b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                + str(len(jpeg)).encode("ascii")
                                + b"\r\n\r\n"
                                + jpeg
                                + b"\r\n"
                            )
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        pass
                    finally:
                        access.release_stream()
                    return
                self._headers(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", 0)

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                if not self._guard_client():
                    return
                path = urlsplit(self.path).path
                if path == "/login":
                    if not access.login_allowed(self._client_address):
                        self._login_page(failed=True)
                        return
                    body = self._read_body(1024, "application/x-www-form-urlencoded")
                    if body is None:
                        return
                    if not body:
                        self._login_page(failed=True)
                        return
                    try:
                        fields = parse_qs(
                            body.decode("utf-8"),
                            keep_blank_values=True,
                            max_num_fields=2,
                        )
                    except (UnicodeDecodeError, ValueError):
                        self._login_page(failed=True)
                        return
                    candidates = fields.get("token", [])
                    session = access.create_session(
                        candidates[0] if len(candidates) == 1 else "",
                        self._client_address,
                    )
                    if session is None:
                        self._login_page(failed=True)
                        return
                    session_id, _ = session
                    cookie = (
                        f"{SESSION_COOKIE}={session_id}; Path=/; HttpOnly; "
                        f"SameSite=Strict; Max-Age={round(access.session_seconds)}"
                    )
                    self._headers(
                        HTTPStatus.SEE_OTHER,
                        "text/plain; charset=utf-8",
                        0,
                        extra=(("Location", "/"), ("Set-Cookie", cookie)),
                    )
                    return
                if path not in {
                    "/api/notifications",
                    "/api/roi",
                    "/api/mode",
                    "/api/users/block",
                    "/api/invite-codes",
                    "/api/invite-codes/revoke",
                }:
                    self._headers(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", 0)
                    return
                body = self._read_body(4096, "application/json")
                if body is None:
                    return
                csrf_token = self._require_session()
                if csrf_token is None:
                    return
                supplied_csrf = self.headers.get("X-CSRF-Token", "")
                if (
                    not secrets.compare_digest(supplied_csrf, csrf_token)
                    or not self._same_origin()
                ):
                    self._headers(HTTPStatus.FORBIDDEN, "text/plain; charset=utf-8", 0)
                    return
                try:
                    payload = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
                    self._headers(HTTPStatus.BAD_REQUEST, "text/plain; charset=utf-8", 0)
                    return
                if not isinstance(payload, dict):
                    self._send_json({"error": "Некорректный запрос"}, HTTPStatus.BAD_REQUEST)
                    return
                try:
                    if path == "/api/notifications":
                        enabled = payload["enabled"]
                        if not isinstance(enabled, bool):
                            raise ValueError("enabled must be a boolean")
                        state.set_notifications_enabled(enabled)
                    elif path == "/api/roi":
                        state.set_roi_polygon(payload["polygon"])
                    elif path == "/api/mode":
                        state.set_mode(payload["mode"])
                    elif subscriber_store is None:
                        self._send_json(
                            {"error": "Telegram отключён"},
                            HTTPStatus.SERVICE_UNAVAILABLE,
                        )
                        return
                    elif path == "/api/invite-codes":
                        label = payload.get("label", "")
                        if not isinstance(label, str) or len(label) > 80:
                            raise ValueError("invalid label")
                        self._send_json(subscriber_store.create_invitation_code(label))
                        return
                    elif path == "/api/invite-codes/revoke":
                        code_id = payload["id"]
                        if not isinstance(code_id, int) or isinstance(code_id, bool):
                            raise ValueError("invalid code ID")
                        if not subscriber_store.revoke_invitation_code(code_id):
                            self._send_json(
                                {"error": "Код уже использован, отозван или не найден"},
                                HTTPStatus.CONFLICT,
                            )
                            return
                        self._send_json({"ok": True})
                        return
                    else:
                        user_key = payload["user_key"]
                        blocked = payload["blocked"]
                        if not isinstance(user_key, str) or not isinstance(blocked, bool):
                            raise ValueError("invalid user block request")
                        matches = subscriber_store.find_users(user_key)
                        if len(matches) != 1:
                            self._send_json(
                                {"error": "Пользователь не найден"},
                                HTTPStatus.NOT_FOUND,
                            )
                            return
                        subscriber_store.set_blocked(matches[0][0], blocked)
                        self._send_json({"ok": True})
                        return
                except SubscriberCapacityError:
                    self._send_json(
                        {"error": "Слишком много неиспользованных кодов"},
                        HTTPStatus.CONFLICT,
                    )
                    return
                except (KeyError, TypeError, ValueError):
                    self._send_json({"error": "Некорректный запрос"}, HTTPStatus.BAD_REQUEST)
                    return
                response = json.dumps(state.snapshot(), ensure_ascii=False).encode("utf-8")
                self._headers(HTTPStatus.OK, "application/json; charset=utf-8", len(response))
                self.wfile.write(response)

            def _method_not_allowed(self) -> None:
                self._headers(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    "text/plain; charset=utf-8",
                    0,
                    extra=(("Allow", "GET, POST"),),
                )

            do_PUT = _method_not_allowed
            do_PATCH = _method_not_allowed
            do_DELETE = _method_not_allowed
            do_OPTIONS = _method_not_allowed
            do_TRACE = _method_not_allowed

        return Handler

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        try:
            is_unspecified = ipaddress.ip_address(host).is_unspecified
        except ValueError:
            is_unspecified = False
        visible_host = "127.0.0.1" if is_unspecified else host
        return f"http://{visible_host}:{port}"

    def start(self) -> None:
        self._thread.start()
        LOG.info("Демонстрационная панель: %s", self.url)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread.is_alive():
            self._thread.join(timeout=3)
