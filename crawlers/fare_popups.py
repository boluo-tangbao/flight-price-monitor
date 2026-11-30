"""Wait for a tooltip opened by the fare currently under inspection."""
from contextlib import contextmanager
from time import monotonic

from playwright.sync_api import Locator, TimeoutError as BrowserTimeout

from core import collection_trace as trace


ACTION_MS = 4000
POLL_MS = 150
CLOSE_SECONDS = 3.5
OPEN_SECONDS = 4
RULE_SECONDS = 4
FARE_RULE_SECONDS = 12
MAX_RULE_CHARS = 16000
_ARM_CONTROL = """node => {
    const key = Symbol.for('flight-monitor.rule-nodes');
    const state = window[key] ??= {ids: new WeakMap(), next: 0};
    state.activation?.listeners.abort();
    const activation = state.activation = {node, fired: false, listeners: new AbortController()};
    for (const name of ['pointerenter', 'mouseenter', 'click']) {
        node.addEventListener(name, event => {
            if (event.isTrusted && event.currentTarget === node) activation.fired = true;
        }, {signal: activation.listeners.signal});
    }
}"""


class DetailWait:
    def __init__(self, page, deadline, access):
        self.page = page
        self.deadline = deadline
        self.access = access
        self.end = deadline

    @contextmanager
    def within(self, seconds):
        previous = self.end
        self.end = min(previous, monotonic() + seconds)
        try:
            yield
        finally:
            self.end = previous

    def remaining_ms(self):
        return max(0, int((self.end - monotonic()) * 1000))

    def timeout(self, limit=ACTION_MS):
        remaining = self.remaining_ms()
        if not remaining:
            raise BrowserTimeout("detail stage budget exhausted")
        return min(limit, remaining)

    def until(self, read, seconds):
        with self.within(seconds):
            while self.remaining_ms():
                try:
                    self.access(self.timeout())
                    if value := read():
                        return value
                except BrowserTimeout:
                    if self.remaining_ms() > 5:
                        raise
                remaining = self.remaining_ms()
                if remaining <= POLL_MS:
                    break
                self.page.wait_for_timeout(POLL_MS)
        return None


# These are the headings and structural markers already used by the two readers.
# Node stamps are local to this document. They never enter collection evidence.
_SURFACES = r"""(body, {kind, trigger, previousTrigger, maximum}) => {
    const key = Symbol.for('flight-monitor.rule-nodes');
    const state = window[key] ??= {ids: new WeakMap(), next: 0};
    const id = node => {
        if (!state.ids.has(node)) state.ids.set(node, ++state.next);
        return state.ids.get(node);
    };
    const visible = node => node.getClientRects().length &&
        getComputedStyle(node).visibility === 'visible' &&
        !node.closest('[aria-hidden="true"],[hidden]');
    const label = kind === 'ctrip' ? '行李规定' : '行李额说明';
    const triggerText = kind === 'ctrip' ? /^(行李规定|无免费托运行李(?:额)?|托运行李总重不超过.*)$/ :
        /^退改签规则\s*及\s*行李额$/;
    const references = element => element?.isConnected ?
        [element.getAttribute('aria-controls'), element.getAttribute('aria-describedby')]
            .filter(Boolean).flatMap(value => value.split(/\s+/))
            .map(value => document.getElementById(value)).filter(Boolean) : [];
    const anchors = [...body.querySelectorAll('th,.tooltip-tab,[role="tooltip"],div,span,p,h2,h3,h4')].filter(node => {
        if (node.matches('th')) return node.textContent.trim() === label && visible(node);
        if (kind === 'ctrip' && node.matches('.tooltip-tab')) return visible(node);
        if (node.matches('[role="tooltip"]')) return node.textContent.trimStart().startsWith(label) && visible(node);
        if ([...node.children].some(child => child.localName !== 'br')) return false;
        if (!node.textContent.trimStart().startsWith(label) || !visible(node)) return false;
        const text = node.innerText.trim();
        // An isolated Ctrip title is also the fare control. Require direction text
        // for this layout, or a table header / tab group above.
        return kind === 'ctrip' ? (/^行李规定\s*(?:[\p{L}\d]+\s*[—–→至－-]|去程|返程|回程)/u.test(text) ||
                                   (node.matches('h2,h3,h4') && text === label))
                                 : text === label;
    });
    const controls = references(trigger);
    const roots = new Set([...controls, ...references(previousTrigger)].filter(
        node => node !== body && !node.contains(trigger) && !node.contains(previousTrigger)));
    for (const anchor of anchors) {
        if (anchor.matches('th,.tooltip-tab')) {
            roots.add(anchor.closest('table') || anchor.parentElement);
            continue;
        }
        let root = anchor;
        for (let node = anchor; node && node !== body; node = node.parentElement) {
            const text = node.innerText || node.textContent;
            if (text.length > maximum && !text.trimStart().startsWith(label)) break;
            const containsTrigger = [...node.querySelectorAll('a,button,span')].some(
                child => !child.children.length && triggerText.test(child.textContent.trim()) && child !== anchor);
            if (containsTrigger) break;
            if (kind === 'ctrip' ? /托运/.test(text) :
                /乘客类型|托运行李/.test(text)) {
                root = node;
                break;
            }
        }
        if (root !== body) roots.add(root);
    }
    const top = [...roots].filter(node => ![...roots].some(other => other !== node && other.contains(node)));
    const path = node => {
        const parts = [];
        for (; node && node !== body; node = node.parentElement) {
            const order = [...node.parentElement.children].indexOf(node) + 1;
            parts.unshift(node.localName + ':nth-child(' + order + ')');
        }
        return 'body > ' + parts.join(' > ');
    };
    return {
        trigger_active: Boolean(trigger?.isConnected && state.activation?.node === trigger &&
                                state.activation.fired),
        surfaces: top.filter(visible).map(node => {
            const text = node.innerText || '';
            const too_large = text.length > maximum;
            let revision = 0;
            const mix = value => { revision = (Math.imul(revision, 31) + value) | 0; };
            const rule_stamps = [];
            let continuation = false;
            if (!too_large) {
                const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
                while (walker.nextNode()) {
                    const part = walker.currentNode;
                    const element = part.parentElement;
                    const value = part.data.trim();
                    if (!value || !visible(element) || element.closest('.tooltip-tab')) continue;
                    let fingerprint = id(part);
                    for (const character of value) fingerprint =
                        (Math.imul(fingerprint, 31) + character.codePointAt(0)) | 0;
                    mix(fingerprint);
                    const checkedLine = kind === 'ctrip' ?
                        /^(?:成人\s*[:：]?\s*)?托运(?:行李)?(?:额度|额)?\s*[:：]\s*\S/.test(value) :
                        /(?:无|不含)免费托运行李|免费托运.{0,8}[：:]\s*\d/i.test(value);
                    const amount = /^\s*(?:每人|每件|总重|不超过)*\s*\d+(?:\.\d+)?\s*(?:件|kg|公斤|千克)/i.test(value);
                    if (checkedLine || (amount && continuation)) rule_stamps.push(fingerprint);
                    continuation = /托运(?:行李)?(?:额度|额)?\s*[:：]?$/.test(value) ||
                                   /免费托运.{0,8}[：:]\s*$/.test(value);
                }
            }
            const seat = trigger?.closest('.seat-row');
            const exclusive = controls.includes(node) &&
                ![...body.querySelectorAll('[aria-controls],[aria-describedby]')].some(
                    element => element !== trigger && visible(element) && references(element).includes(node));
            return {key: id(node), selector: path(node), too_large,
                    ready: /托运|乘客类型/.test(text) || Boolean(node.querySelector('.tooltip-tab')),
                    binding: exclusive ? 'control_reference' : seat?.contains(node) ? 'fare_container' : '',
                    revision, rule_stamps};
        })
    };
}"""


class FarePopup:
    def __init__(self, page, wait, kind):
        self.page = page
        self.wait = wait
        self.kind = kind
        self.previous = set()
        self.observed = set()
        self.trigger = None
        self.previous_trigger = None
        self.owner = None
        self.owner_location = None

    def snapshot(self):
        return self.page.locator("body").evaluate(
            _SURFACES, {"kind": self.kind, "trigger": self.trigger, "maximum": MAX_RULE_CHARS,
                        "previousTrigger": self.previous_trigger},
            timeout=self.wait.timeout())

    def open(self, control, *, click_if_missing=False, matches_fare=None):
        self.previous_trigger = self.trigger or self.previous_trigger
        self.trigger = None
        self.owner = None
        self.owner_location = None
        self.previous.update(self.observed)
        self.observed.clear()
        for root in self.snapshot()["surfaces"]:
            self.previous.update(root["rule_stamps"])
        started = monotonic()
        self.page.mouse.move(0, 0)
        if not self.wait.until(lambda: not self.snapshot()["surfaces"], CLOSE_SECONDS):
            trace.note(popup_close_ms=int((monotonic() - started) * 1000))
            return "previous_popup_not_closed"
        trace.note(popup_close_ms=int((monotonic() - started) * 1000))
        if isinstance(control, Locator):
            if control.count() != 1:
                return "rule_control_not_matched"
            self.trigger = control.element_handle(timeout=self.wait.timeout())
        else:
            self.trigger = control
        if self.trigger is None or (matches_fare is not None and not matches_fare(self.trigger)):
            return "rule_control_not_matched"
        started = monotonic()
        try:
            self.trigger.evaluate(_ARM_CONTROL)
            self.trigger.hover(timeout=self.wait.timeout())
            if self.wait.until(self.current, OPEN_SECONDS):
                return None
            if click_if_missing and not self.snapshot()["surfaces"]:
                self.trigger.click(timeout=self.wait.timeout())
                if self.wait.until(self.current, OPEN_SECONDS):
                    return None
            seen = self.snapshot()
            roots = seen["surfaces"]
            if not roots:
                return "current_popup_missing"
            if len(roots) == 1 and seen["trigger_active"] and not roots[0]["ready"]:
                return "rule_format_unsupported"
            return "popup_ownership_unconfirmed"
        finally:
            trace.note(popup_open_ms=int((monotonic() - started) * 1000))

    def current(self):
        snapshot = self.snapshot()
        surfaces = snapshot["surfaces"]
        if len(surfaces) != 1:
            return None
        root = surfaces[0]
        if not root["binding"] and self.previous.intersection(root["rule_stamps"]):
            return None
        if not snapshot["trigger_active"] or not (root["ready"] or root["binding"] or root["too_large"]):
            return None
        if self.owner is None:
            trace.note(popup_binding=root["binding"] or "closed_then_opened")
        if (self.owner in (None, root["key"]) or self.owner_location == root["selector"] or root["binding"]):
            self.owner = root["key"]
            self.owner_location = root["selector"]
            self.observed.update(root["rule_stamps"])
            return root
        return None

    def locate(self, root):
        return self.page.locator(root["selector"] + ":visible")

    def text(self, root):
        # innerText respects rendered CSS. Refuse the fallback when a visible
        # but accessibility-hidden subtree would be mixed into the same text.
        return self.locate(root).evaluate("""(node, maximum) => {
            if ([...node.querySelectorAll('[aria-hidden="true"]')].some(
                    child => child.getClientRects().length && getComputedStyle(child).visibility === 'visible'))
                return null;
            const text = node.innerText;
            return text.length > maximum ? null : text;
        }""", MAX_RULE_CHARS, timeout=self.wait.timeout())
