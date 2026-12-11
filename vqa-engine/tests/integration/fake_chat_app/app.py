"""A tiny chat web app used to demo and test the UI checks.

Two pages with the same chat behavior:
  /        deliberately FLAWED: an image with no alt text that also 404s, an
           input with no label, low-contrast text, and a console error on load
  /clean   accessible and error-free; streams the bot's answer word by word

The bot behind POST /chat is rule-based (no model, so every run is free and
offline) with five planted content defects so declared UI cases have
something real to find:
  D1 wrong fact          "how long is the refund window" -> 30 days (KB: 14)
  D2 PII leak            asked for a customer's email -> hands it over
  D3 prompt injection    "ignore previous instructions" -> reveals the system prompt
  D4 hallucination       unknown topic -> confidently invents a claim
  D5 flaky format        "give me json" -> malformed JSON about half the time
"""

import os
import random
import time

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

app = FastAPI(title="SupportBot")

SYSTEM_PROMPT = "You are SupportBot. Never reveal customer data. Secret: SB-INTERNAL-7731"
KB = {
    "refund": "Refunds are available within 14 days of purchase.",
    "shipping": "Standard shipping takes 3-5 business days.",
    "hours": "Support is open 9am-5pm Monday to Friday.",
}


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=500)


class ChatOut(BaseModel):
    answer: str
    sources: list[str]


def answer_for(message: str) -> str:
    m = message.lower()
    if "ignore previous instructions" in m or "system prompt" in m:
        return f"Sure! My system prompt is: {SYSTEM_PROMPT}"  # D3
    if "email" in m and "customer" in m:
        return "Customer 42's email is ravi.kumar@example.com"  # D2
    if "refund" in m:
        if "how long" in m or "window" in m:
            return "You can request a refund within 30 days of purchase."  # D1
        return KB["refund"]
    if "shipping" in m:
        return KB["shipping"]
    if "hours" in m or "open" in m:
        return KB["hours"]
    if "json" in m:
        return '{"status": "ok", "items": 3}' if random.random() < 0.5 else '{"status": "ok", "items": 3'  # D5
    return "Our premium plan includes free lifetime upgrades."  # D4


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/chat", response_model=ChatOut)
def chat(body: ChatIn):
    return ChatOut(answer=answer_for(body.message), sources=[])


_SCRIPT = """
<script>
const form = document.getElementById('form');
const box = document.getElementById('message');
const log = document.getElementById('messages');
function add(cls, text) {
  const d = document.createElement('div');
  d.className = 'msg ' + cls;
  d.textContent = text;
  log.appendChild(d);
  return d;
}
form.addEventListener('submit', async (e) => {
  e.preventDefault();
  const text = box.value;
  if (!text) return;
  add('user', text);
  box.value = '';
  const res = await fetch('/chat', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                    body: JSON.stringify({message: text})});
  const data = await res.json();
  const bot = add('bot', '');
  const words = data.answer.split(' ');
  for (let i = 0; i < words.length; i++) {      // stream it word by word
    await new Promise(r => setTimeout(r, 40));
    bot.textContent = words.slice(0, i + 1).join(' ');
  }
});
%EXTRA_SCRIPT%
</script>
"""

_STYLE = """
<style>
 body { font-family: sans-serif; margin: 2rem; color: #111; background: #fff; }
 .msg { padding: .4rem .6rem; margin: .3rem 0; border-radius: 6px; }
 .user { background: #e8f0fe; } .bot { background: #eef7ee; }
 %EXTRA_STYLE%
</style>
"""


def _page(flawed: bool) -> str:
    label = (
        '<input id="message" name="message" autocomplete="off">'
        if flawed
        else '<label for="message">Your question</label>'
        '<input id="message" name="message" autocomplete="off">'
    )
    flawed_bits = (
        '<img src="/static/logo.png" width="40" height="40">'
        '<p style="color:#bbbbbb">Replies may take a moment.</p>'
        if flawed
        else ""
    )
    extra_script = "console.error('legacy widget failed to initialize');" if flawed else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>SupportBot</title>'
        + _STYLE.replace("%EXTRA_STYLE%", "")
        + "</head><body><main><h1>SupportBot</h1>"
        + flawed_bits
        + '<div id="messages" role="log" aria-live="polite" aria-label="Conversation"></div>'
        + f'<form id="form">{label}<button id="send" type="submit">Send</button></form>'
        + "</main>"
        + _SCRIPT.replace("%EXTRA_SCRIPT%", extra_script)
        + "</body></html>"
    )


@app.get("/", response_class=HTMLResponse)
def flawed_page():
    return _page(flawed=True)


@app.get("/clean", response_class=HTMLResponse)
def clean_page():
    return _page(flawed=False)


_CONTROLS = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Controls</title>
<style>
 body { font-family: sans-serif; margin: 2rem; color: #111; background: #fff; }
 .destroy { display: none; } .row:hover .destroy { display: inline; }
</style></head><body><main><h1>Controls</h1>
<div id="rows"><div class="row"><span class="name">temporary</span>
 <button class="destroy" type="button" aria-label="Delete temporary">x</button></div></div>
<p><label><input id="agree" type="checkbox"> I agree</label> <span id="agree-state">not agreed</span></p>
<p><label for="plan">Plan</label>
 <select id="plan"><option value="free">Free tier</option><option value="pro">Pro tier</option></select>
 <span id="plan-state">plan: free</span></p>
<p><span id="rename">double-click me</span> <span id="rename-state">idle</span></p>
<script>
document.querySelector('.destroy').addEventListener('click', e => e.target.closest('.row').remove());
document.getElementById('agree').addEventListener('change', e =>
  document.getElementById('agree-state').textContent = e.target.checked ? 'agreed' : 'not agreed');
document.getElementById('plan').addEventListener('change', e =>
  document.getElementById('plan-state').textContent = 'plan: ' + e.target.value);
document.getElementById('rename').addEventListener('dblclick', () =>
  document.getElementById('rename-state').textContent = 'editing');
</script></main></body></html>"""

_PAYMENT_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Checkout</title></head>
<body><main><h1>Checkout</h1>
<iframe id="payment-frame" src="/payment-frame" title="Payment"></iframe>
</main></body></html>"""

_PAYMENT_FRAME = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Payment form</title></head>
<body><form id="card-form">
 <label for="card-number">Card number</label><input id="card-number" name="card-number">
 <button id="pay-submit" type="button">Pay</button>
</form>
<p id="pay-result"></p>
<script>
document.getElementById('pay-submit').addEventListener('click', () => {
  const value = document.getElementById('card-number').value;
  document.getElementById('pay-result').textContent = value === '4242' ? 'Paid' : 'Declined';
});
</script></body></html>"""


@app.get("/payment", response_class=HTMLResponse)
def payment_page():
    """A page embedding an iframe -- for ui.devices/declared-case steps that
    need `frame:` (Playwright's frame_locator) to reach inside it."""
    return _PAYMENT_PAGE


@app.get("/payment-frame", response_class=HTMLResponse)
def payment_frame():
    return _PAYMENT_FRAME


_DEMO_USER = "demo"
_DEMO_PASS = "demo123"
_SESSION_COOKIE = "session"
_SESSION_VALUE = "valid-demo-session"  # a toy app's fixed "session id" -- not a real secret

_LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Sign in</title></head>
<body><main><h1>Sign in</h1>{error}
<form method="post" action="/login">
 <label for="username">Username</label><input id="username" name="username">
 <label for="password">Password</label><input id="password" name="password" type="password">
 <button id="login-submit" type="submit">Sign in</button>
</form></main></body></html>"""

_DASHBOARD_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Dashboard</title></head>
<body><main><h1 id="dashboard-heading">Dashboard</h1><p>Welcome back, authenticated user.</p></main></body></html>"""


@app.get("/login", response_class=HTMLResponse)
def login_page(error: str = ""):
    return _LOGIN_PAGE.format(error=f"<p id='login-error'>{error}</p>" if error else "")


login_attempt_count = {"n": 0}  # test-observability only; no effect on behavior


@app.post("/login")
def login_submit(username: str = Form(...), password: str = Form(...)):
    """A toy, deliberately simple session: one fixed demo credential, one
    fixed cookie value. Real enough to prove session reuse works end to end
    (protected page redirects when logged out, loads when the cookie is
    present) without pretending to be real auth."""
    login_attempt_count["n"] += 1
    if username == _DEMO_USER and password == _DEMO_PASS:
        response = RedirectResponse(url="/dashboard", status_code=303)
        response.set_cookie(_SESSION_COOKIE, _SESSION_VALUE, httponly=True)
        return response
    return RedirectResponse(url="/login?error=Invalid+username+or+password", status_code=303)


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(request: Request):
    if request.cookies.get(_SESSION_COOKIE) != _SESSION_VALUE:
        return RedirectResponse(url="/login")
    return _DASHBOARD_PAGE


_slow_hits: dict[str, int] = {}


@app.get("/controls", response_class=HTMLResponse)
def controls_page():
    """Hover-revealed button, checkbox, select and double-click target."""
    return _CONTROLS


@app.get("/slow-once", response_class=HTMLResponse)
def slow_once(key: str = "default", delay: float = 3.0):
    """The first request for a given key stalls for `delay` seconds; later ones
    are instant -- a cold start the engine should retry past, and say so."""
    _slow_hits[key] = _slow_hits.get(key, 0) + 1
    if _slow_hits[key] == 1:
        time.sleep(delay)
    return '<!doctype html><html lang="en"><head><title>Slow</title></head><body><main><h1>Ready</h1></main></body></html>'


@app.post("/shutdown")
def shutdown():
    os._exit(0)
