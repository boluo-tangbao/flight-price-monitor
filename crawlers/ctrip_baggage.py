"""Parse the adult checked baggage shown in an identified Ctrip fare tooltip."""
import math
import re
import unicodedata
from time import monotonic

from core import collection_trace as trace
from .fare_popups import MAX_RULE_CHARS, RULE_SECONDS


CITY_ALIASES = {
    "SHA": {"上海", "浦东", "虹桥", "PVG"},
    "OSA": {"大阪", "关西", "伊丹", "KIX", "ITM"},
    "TYO": {"东京", "成田", "羽田", "NRT", "HND"},
    "BJS": {"北京", "首都", "大兴", "PEK", "PKX"},
    "FUK": {"福冈"},
}
LEGS = {"去程": "outbound", "返程": "inbound", "回程": "inbound"}
ROUTE_SEPARATOR = re.compile(r"<[-—–]+|[←↔⇄⇌]|[-—–]+>?|→|至")
ROUTE_LABEL = re.compile(r"^(去程|返程|回程)(?=$|[\s:(])")
PASSENGER = re.compile(r"^(成人|儿童|婴儿)(?=$|[\s:：托手随])")
CHECKED = re.compile(r"^托运(?:行李)?(?:额|额度)?(?:\s*[:：]\s*(.*)|\s*)$")
NO_FREE = re.compile(r"^(?:无免费|不含免费)(?:托运(?:行李(?:额度|额)?)?|行李额)[。.]?$")
WEIGHT = r"(\d+(?:\.\d+)?)\s*(?:公斤|千克|kg)"
WEIGHT_PREFIX = r"(?:(?:每件|总重)\s*)?(?:不超过\s*)?"
ALLOWANCE = re.compile(
    rf"^(?:(?:每人\s*)?(\d+)\s*件(?:\s*[,、，]?\s*{WEIGHT_PREFIX}{WEIGHT})?"
    rf"|{WEIGHT_PREFIX}{WEIGHT})[。.]?$", re.I)


def _matches_city(place, city):
    place = re.sub(r"[\s()]", "", place).upper()
    aliases = CITY_ALIASES.get(city, set()) | {city}
    names = "|".join(re.escape(name) for name in aliases)
    return re.fullmatch(rf"(?:(?:{names})(?:国际机场|机场)?)+(?:T\d+)?", place) is not None


def _route_heading(heading, origin, destination):
    """Return whether a section starts here, and its direction when verified."""
    text = unicodedata.normalize("NFKC", heading).strip()
    text = text.removeprefix("行李规定").strip(" :【】[]")
    label = ROUTE_LABEL.match(text)
    if label:
        text = text[label.end():].strip(" :")
        if text.startswith("(") and text.endswith(")"):
            text = text[1:-1].strip()
        if not text:
            return True, LEGS[label[1]]
    places = ROUTE_SEPARATOR.split(text)
    if (len(places) < 2 or not all(any(ch.isalpha() for ch in place) for place in places)
            or re.search(r"托运|手提|随身|公斤|千克|\d\s*(?:件|KG)", text, re.I)):
        return bool(label), None
    if len(places) != 2 or re.search(r"[<←↔⇄⇌]", text):
        return True, None
    start, end = places
    if _matches_city(start, origin) and _matches_city(end, destination):
        leg = "outbound"
    elif _matches_city(start, destination) and _matches_city(end, origin):
        leg = "inbound"
    else:
        leg = None
    return True, leg if not label or leg == LEGS[label[1]] else None


def direction(heading, origin, destination):
    return _route_heading(heading, origin, destination)[1]


def checked_rule(text):
    rule = " ".join(text.split())
    if not rule or len(rule) > 160:
        return None
    value = unicodedata.normalize("NFKC", rule)
    if NO_FREE.fullmatch(value):
        return {"rule": "无免费托运", "no_free": True}
    match = ALLOWANCE.fullmatch(value)
    if not match:
        return None
    count = int(match[1] or 0)
    kg = float(match[2] or match[3] or 0)
    if not math.isfinite(kg) or (match[1] and not count) or ((match[2] or match[3]) and not kg):
        return None
    return {"rule": rule, "confirmed": True, "weight_kg": kg, "pieces": count,
            "additional_fee_cny": 0,
            "weight_basis": "per_piece" if "每件" in value else "total" if "总重" in value else "unspecified"}


def resolve(rows):
    rules = {}
    issue = "rule_direction_missing"
    for leg, values in rows.items():
        parsed = [checked_rule(text) for text in values]
        if any(rule is None for rule in parsed):
            if issue != "rule_conflict":
                issue = "rule_format_unsupported"
            continue
        # Identical entitlements can be shown with different punctuation.
        keys = ("no_free", "pieces", "weight_kg", "weight_basis")
        if len({tuple(rule.get(key) for key in keys) for rule in parsed}) != 1:
            issue = "rule_conflict"
            continue
        rules[leg] = parsed[0]
    return rules, None if len(rules) == 2 else issue


def _checked_lines(lines):
    explicit_passenger = any(PASSENGER.match(line) for line in lines)
    passenger = "" if explicit_passenger else "成人"
    values = []
    for index, line in enumerate(lines):
        if group := PASSENGER.match(line):
            passenger = group[1]
            line = line[group.end():].lstrip(" :：")
        if passenger != "成人":
            continue
        if match := CHECKED.fullmatch(line):
            value = match[1] or ""
            if not value and index + 1 < len(lines):
                value = lines[index + 1]
            values.append(value)
    return values


def text_rules(text, origin, destination):
    if len(text) > MAX_RULE_CHARS:
        return {}, "rule_text_limit_exceeded"
    rows, section = {}, []
    leg = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        is_heading, heading = _route_heading(line, origin, destination)
        # End the verified direction on an unmapped route heading as well.
        if is_heading:
            if leg and (values := _checked_lines(section)):
                rows.setdefault(leg, []).extend(values)
            leg, section = heading, []
        else:
            section.append(line)
    if leg and (values := _checked_lines(section)):
        rows.setdefault(leg, []).extend(values)
    if not rows:
        return {}, "rule_format_unsupported" if "托运" in text else "rule_direction_missing"
    return resolve(rows)


def included_baggage(text, origin="SHA", destination="OSA"):
    return text_rules(text, origin, destination)[0]


_TABLE = r"""root => {
    const visible = node => node.getClientRects().length && getComputedStyle(node).visibility === 'visible'
        && !node.closest('[aria-hidden="true"],[hidden]');
    const groups = [...root.querySelectorAll('.tooltip-tab')].filter(visible);
    const tabs = groups.length === 1 ? [...groups[0].querySelectorAll('a,button,[role="tab"]')]
        .filter(visible).map(tab => ({title: tab.innerText.trim(),
            active: tab.classList.contains('current') || tab.getAttribute('aria-selected') === 'true',
            controls: tab.getAttribute('aria-controls')})) : [];
    const checked = scope => [...scope.querySelectorAll('.luggage-type')].filter(cell => {
        if (!visible(cell) || !/^托运(?:行李)?\s*(?:[：:]|$)/.test(cell.innerText.trim())) return false;
        const row = cell.closest('tr');
        for (let item = row; item; item = item.previousElementSibling) {
            const caption = item.querySelector(':scope > td.caption');
            if (caption) return caption.innerText.trim() === '成人' &&
                (caption.rowSpan === 0 || row.sectionRowIndex - item.sectionRowIndex < caption.rowSpan);
        }
        return false;
    });
    const rows = [];
    for (const title of root.querySelectorAll('th')) {
        if (!visible(title) || title.innerText.trim() !== '行李规定') continue;
        let row = title.parentElement;
        const span = title.rowSpan || row.parentElement.rows.length;
        for (let i = 0; row && i < span; i++, row = row.nextElementSibling) {
            const heading = row.querySelector(':scope > td.sub-tit');
            const content = row.querySelector(':scope > td.sub-table');
            if (heading && content && visible(heading) && visible(content))
                rows.push([heading.innerText, checked(content).map(cell => cell.innerText.trim())]);
        }
    }
    const active = tabs.filter(tab => tab.active);
    const panel = active.length === 1 && active[0].controls ? document.getElementById(active[0].controls) : null;
    const panels = tabs.map(tab => tab.controls && document.getElementById(tab.controls)).filter(Boolean);
    const linked = Boolean(panel && root.contains(panel) && visible(panel) &&
        panels.filter(item => root.contains(item) && visible(item)).length === 1);
    const cells = tabs.length && (!active.some(tab => tab.controls) || linked) ?
        checked(linked ? panel : root) : [];
    const state = window[Symbol.for('flight-monitor.rule-nodes')];
    let revision = 0;
    for (const cell of cells) {
        const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
        while (walker.nextNode()) {
            const part = walker.currentNode;
            if (!visible(part.parentElement) || !part.data.trim()) continue;
            if (!state.ids.has(part)) state.ids.set(part, ++state.next);
            revision = (Math.imul(revision, 31) + state.ids.get(part)) | 0;
            for (const character of part.data.trim())
                revision = (Math.imul(revision, 31) + character.codePointAt(0)) | 0;
        }
    }
    return {rows, tabs, values: cells.map(cell => cell.innerText.trim()), linked, revision};
}"""


def _table_rules(rows, origin, destination):
    scoped = {}
    for headings, lines in rows:
        values = _checked_lines(lines)
        for heading in headings.splitlines():
            if values and (leg := direction(heading, origin, destination)):
                scoped.setdefault(leg, []).extend(values)
    return resolve(scoped)


def read_multi_city_rules(popup, segments):
    def read():
        root = popup.current()
        if not root or root["too_large"]:
            return None
        table = popup.locate(root).evaluate(_TABLE, timeout=popup.wait.timeout())
        matched = {}
        for headings, lines in table["rows"]:
            for heading in headings.splitlines():
                parts = ROUTE_SEPARATOR.split(unicodedata.normalize("NFKC", heading).strip())
                if len(parts) != 2:
                    continue
                candidates = [index for index, segment in enumerate(segments)
                              if _matches_city(parts[0], segment.origin)
                              and _matches_city(parts[1], segment.destination)]
                if len(candidates) == 1 and (values := _checked_lines(lines)):
                    matched.setdefault(candidates[0], []).extend(values)
        rules, _ = resolve(matched)
        current = popup.current()
        if len(rules) == len(segments) and current and (
                current["key"], current["revision"]) == (root["key"], root["revision"]):
            return tuple(rules[index] for index in range(len(segments)))
        return None

    return popup.wait.until(read, RULE_SECONDS)


def _read_tabs(popup, tabs, origin, destination, legs):
    if len(tabs) > 2:
        return "rule_direction_missing"
    targets = {}
    for tab in tabs:
        leg = direction(tab["title"], origin, destination)
        if leg in targets:
            return "rule_conflict"
        if leg:
            targets[leg] = tab
    missing = "rule_direction_missing"
    for leg, tab in targets.items():
        root = popup.current()
        if not root:
            return "popup_ownership_unconfirmed"
        control = popup.locate(root).locator(".tooltip-tab").get_by_text(tab["title"], exact=True)
        if control.count() != 1:
            return "rule_direction_missing"
        state = popup.locate(root).evaluate(_TABLE, timeout=popup.wait.timeout())
        before = state["revision"]
        already_active = any(item["active"] and item["title"] == tab["title"] for item in state["tabs"])
        if not already_active:
            control.click(timeout=popup.wait.timeout())

        def read_tab():
            active_root = popup.current()
            if not active_root or active_root["too_large"]:
                return None
            data = popup.locate(active_root).evaluate(_TABLE, timeout=popup.wait.timeout())
            active = [item["title"] for item in data["tabs"] if item["active"]]
            if active != [tab["title"]] or not (already_active or data["linked"] or
                                                 data["revision"] != before):
                return None
            values = _checked_lines(data["values"])
            after = popup.current()
            if values and after and after["key"] == active_root["key"] and after["revision"] == active_root["revision"]:
                return resolve({leg: values})
            return None

        started = monotonic()
        result = popup.wait.until(read_tab, RULE_SECONDS)
        trace.note(tab_wait_ms=int((monotonic() - started) * 1000))
        if result:
            rules, reason = result
            legs.update(rules)
            if reason != "rule_direction_missing":
                missing = reason
        elif not already_active:
            missing = "direction_content_not_ready"
    return None if len(legs) == 2 else missing


def read_rules(popup, origin, destination, legs):
    reason = "rule_direction_missing"

    def read():
        nonlocal reason
        root = popup.current()
        if not root:
            reason = "popup_ownership_unconfirmed"
            return None
        if root["too_large"]:
            legs.clear()
            reason = "rule_text_limit_exceeded"
            return True
        scope = popup.locate(root)
        data = scope.evaluate(_TABLE, timeout=popup.wait.timeout())
        if data["tabs"]:
            return data["tabs"]
        if data["rows"]:
            rules, failure = _table_rules(data["rows"], origin, destination)
        else:
            text = popup.text(root)
            rules, failure = (text_rules(text, origin, destination) if text is not None
                              else ({}, "rule_format_unsupported"))
        current = popup.current()
        if current and (current["key"], current["revision"]) == (root["key"], root["revision"]):
            reason = failure
            legs.clear()
            legs.update(rules)
            return len(legs) == 2
        reason = "popup_ownership_unconfirmed"
        return None

    started = monotonic()
    try:
        result = popup.wait.until(read, RULE_SECONDS)
        if isinstance(result, list):
            return _read_tabs(popup, result, origin, destination, legs)
        return reason
    finally:
        trace.note(rule_wait_ms=int((monotonic() - started) * 1000))
