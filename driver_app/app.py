"""The Gradio driver chat. All state of a visitor lives in one server-side `gr.State` dict (the api session token is in
it and nowhere else: never in a component value, never in the page, never logged)."""
from __future__ import annotations

import html
import logging
from dataclasses import dataclass, field
from types import SimpleNamespace

import gradio as gr

from driver_app.client import SESSION_ENDED, ApiClient, ApiError

log = logging.getLogger("driver_app")
MAX_BUTTONS = 6
CONFIRMED_STATES = frozenset({"CONFIRMED", "IN_PROGRESS"})
DEFAULT_POLL_S = 10
DEFAULT_MAX_CHARS = 2000


def esc(value) -> str:
    """Everything that comes from the api (bot, ops, order data) is shown as text, never as markup."""
    return html.escape(str(value if value is not None else ""), quote=True)


def client_ip(request) -> str | None:
    """Real client IP: the proxy's own X-Forwarded-For entry (rightmost), else the socket peer."""
    if request is None:
        return None
    xff = (getattr(request, "headers", None) or {}).get("x-forwarded-for", "")
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    if parts:
        return parts[-1]
    return getattr(getattr(request, "client", None), "host", None)


def card_markdown(card: dict | None) -> str:
    """'Confirmed' appears only when the api says CONFIRMED / IN_PROGRESS."""
    if not card or card.get("state") in (None, "", "NONE"):
        return "**No booking yet.**"
    state = card["state"]
    head = ("**Confirmed by ops.**" if state in CONFIRMED_STATES
            else "**Held / requested, not confirmed.** Waiting for ops to confirm.")
    rows = [("Order", card.get("order_reference")), ("Destination", card.get("destination")),
            ("Window", card.get("window")), ("Dock", card.get("dock")), ("Arrive by", card.get("arrive_by"))]
    if state == "HELD":
        rows.append(("Hold expires", card.get("expires")))
    return "\n".join([head, *[f"- {k}: {esc(v)}" for k, v in rows if v]])


@dataclass
class View:
    signed_in: bool = False
    error: str = ""
    notice: str = ""
    messages: list[dict] = field(default_factory=list)
    card: str = ""
    buttons: list[tuple[str, str]] = field(default_factory=list)  # (label, text)
    clear_box: bool = False


class Controller:
    """UI logic, free of Gradio types. `state` is the per-visitor dict; methods return (state, View)."""

    def __init__(self, client: ApiClient):
        self.client = client
        self._config: dict | None = None

    @property
    def config(self) -> dict:
        if self._config is None:
            try:
                self._config = self.client.config()
            except ApiError:
                return {}  # try again next time
        return self._config

    @property
    def poll_seconds(self) -> int:
        return int(self.config.get("driver_poll_seconds") or DEFAULT_POLL_S)

    def _chat_view(self, state: dict, ip: str | None, notice: str = "") -> tuple[dict, View]:
        data = self.client.chat(state["token"], ip=ip)
        msgs = [{"role": "user" if m.get("mine") else "assistant",
                 "content": esc(m.get("text")) if m.get("mine")
                 else f"**{esc(m.get('who') or m.get('sender'))}:** {esc(m.get('text'))}"}
                for m in data.get("messages", [])]
        buttons = [(a["label"], a["text"]) for a in [*data.get("actions", []), *data.get("option_buttons", [])]]
        if data.get("takeover"):
            notice = notice or "An ops team member is replying in this chat."
        return state, View(True, notice=notice, messages=msgs, card=card_markdown(data.get("card")),
                           buttons=buttons[:MAX_BUTTONS])

    @staticmethod
    def _signed_out(error: str = "") -> tuple[dict, View]:
        return {}, View(False, error=error)

    def _guard(self, state: dict, ip, fn):
        if not state or not state.get("token"):
            return self._signed_out()
        try:
            return fn()
        except ApiError as exc:
            if exc.session_ended:
                return self._signed_out(SESSION_ENDED)
            try:
                return self._chat_view(state, ip, notice=exc.message)
            except ApiError:
                return state, View(True, notice=exc.message)

    def signin(self, code: str, truck: str, state: dict, ip: str | None) -> tuple[dict, View]:
        try:
            res = self.client.signin(code or "", truck or "", ip=ip)
        except ApiError as exc:
            log.info("sign-in failed")
            return self._signed_out(exc.message)
        state = {"token": res.token, "shipment_id": res.shipment_id}
        log.info("sign-in ok")
        return self._guard(state, ip, lambda: self._chat_view(state, ip))

    def refresh(self, state: dict, ip: str | None) -> tuple[dict, View]:
        return self._guard(state, ip, lambda: self._chat_view(state, ip))

    def send(self, text: str, state: dict, ip: str | None) -> tuple[dict, View]:
        text = (text or "").strip()
        if not text:
            return self.refresh(state, ip)
        cap = int(self.config.get("max_driver_message_chars") or DEFAULT_MAX_CHARS)

        def go():
            if len(text) > cap:
                return self._chat_view(state, ip, notice=f"That message is too long (maximum {cap} characters).")
            self.client.send(state["token"], text, ip=ip)
            _, view = self._chat_view(state, ip)
            view.clear_box = True
            return state, view
        return self._guard(state, ip, go)

    def quick(self, index: int, state: dict, ip: str | None) -> tuple[dict, View]:
        """The text of a quick action is looked up again from the api's own list for this visitor."""
        def go():
            _, view = self._chat_view(state, ip)
            if index >= len(view.buttons):
                return state, view
            return self.send(view.buttons[index][1], state, ip)
        return self._guard(state, ip, go)

    def signout(self, state: dict, ip: str | None) -> tuple[dict, View]:
        if state and state.get("token"):
            self.client.signout(state["token"], ip=ip)
        return self._signed_out()


def build_app(client: ApiClient | None = None, *, api_base_url: str = "http://api:8000"):
    """-> (gr.Blocks demo, handlers). `handlers` are the plain callables wired to the UI (tests call them directly)."""
    ctl = Controller(client or ApiClient(api_base_url))

    def render(state: dict, view: View) -> list:
        buttons = [gr.update(visible=False)] * MAX_BUTTONS
        for i, (label, _text) in enumerate(view.buttons):
            buttons[i] = gr.update(value=label, visible=True)
        return [state, gr.update(visible=not view.signed_in), gr.update(visible=view.signed_in), view.error,
                gr.update(value=view.messages), view.card, view.notice, *buttons,
                gr.update(value="") if view.clear_box else gr.update()]

    def h_signin(code, truck, state, request: gr.Request = None):
        return render(*ctl.signin(code, truck, state or {}, client_ip(request)))

    def h_refresh(state, request: gr.Request = None):
        return render(*ctl.refresh(state or {}, client_ip(request)))

    def h_send(text, state, request: gr.Request = None):
        return render(*ctl.send(text, state or {}, client_ip(request)))

    def h_quick(index):
        def run(state, request: gr.Request = None):
            return render(*ctl.quick(index, state or {}, client_ip(request)))
        return run

    def h_signout(state, request: gr.Request = None):
        return render(*ctl.signout(state or {}, client_ip(request)))

    with gr.Blocks(title="SetuHaul driver chat") as demo:
        state = gr.State({})
        gr.Markdown("# SetuHaul driver chat")
        with gr.Group(visible=True) as signin_group:
            code = gr.Textbox(label="Handover code", max_lines=1)
            truck = gr.Textbox(label="Truck number", max_lines=1)
            signin_btn = gr.Button("Sign in", variant="primary")
        error = gr.Markdown("", sanitize_html=True)
        with gr.Group(visible=False) as chat_group:
            card = gr.Markdown("", sanitize_html=True)
            notice = gr.Markdown("", sanitize_html=True)
            chatbot = gr.Chatbot(height=420, sanitize_html=True, allow_tags=False, render_markdown=True, buttons=[])
            with gr.Row():
                quick_btns = [gr.Button("", visible=False, size="sm") for _ in range(MAX_BUTTONS)]
            with gr.Row():
                box = gr.Textbox(show_label=False, placeholder="Type your message", scale=5, max_lines=4)
                send_btn = gr.Button("Send", variant="primary", scale=1)
            signout_btn = gr.Button("Sign out", size="sm")
        timer = gr.Timer(ctl.poll_seconds)
        outs = [state, signin_group, chat_group, error, chatbot, card, notice, *quick_btns, box]
        signin_btn.click(h_signin, [code, truck, state], outs, api_name=False)
        box.submit(h_send, [box, state], outs, api_name=False)
        send_btn.click(h_send, [box, state], outs, api_name=False)
        for i, b in enumerate(quick_btns):
            b.click(h_quick(i), [state], outs, api_name=False)
        signout_btn.click(h_signout, [state], outs, api_name=False)
        timer.tick(h_refresh, [state], outs, api_name=False, show_progress="hidden")
    return demo, SimpleNamespace(controller=ctl, signin=h_signin, refresh=h_refresh, send=h_send, quick=h_quick,
                                 signout=h_signout, render=render, outputs=outs)
