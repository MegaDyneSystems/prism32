"""Generic web automation framework for Prism32 agents — /web
=============================================================

Site-agnostic web interaction: ONE command surface that works on ANY
website (forums, admin panels, shops, search engines, social sites,
local apps) — no site-specific commands, no hardcoded site selectors.
Built on the browser-control plugins (firefox_browser: Marionette /
chrome_browser: CDP) and the SEPARATE automation window they launch
(`firefox --profile /tmp/prism32_browser --new-instance` /
`chrome --user-data-dir=/tmp/prism32_chrome --new-window`) — the
operator's everyday browser window is never disturbed.

Commands
--------
  /web open <url>                          open any URL in the automation window
  /web find <selector> [action]            find elements; optionally act
                                           (count|text|href|value|html|exists|click)
  /web click <selector>                    click any element
  /web type <selector> <text>              type into any input
  /web select <selector> <option>          choose a <select> option
  /web check <selector> [on|off]           toggle any checkbox/radio
  /web submit <selector>                   submit any form
  /web read [selector]                     read page content or one element
  /web extract <url> <css_selector> [attr] extract data from any page
  /web fill <url> <field1=value1> ...      fill any form (smart detection)
  /web upload <selector> <file_path>       upload to any file input
  /web screenshot [path]                   screenshot the current page
  /web tabs                                list tabs of the automation window
  /web wait <selector> [timeout]           wait for a (dynamic) element
  /web js <javascript>                     execute JS on the page
  /web search <query>                      search on the CURRENT site
                                           (auto-detects the search box)
  /web monitor <url> <selector> [interval] watch any element for changes
  /web monitor stop|status                 manage watchers

Key design
----------
* Works on ANY website.  Form fields are auto-detected by name, id,
  placeholder, label text, aria-label, data-testid or CSS class;
  search boxes, submit buttons and navigation are auto-detected too.
* Element primitives handle complex layouts: clicks scroll into view
  and work through modals/overlays, typing drives native value setters
  plus input/change events (frameworks notice), selects/checkboxes
  fire proper events, waits cover dynamic content.
* The isolated automation window is used — never the operator's main
  browser, never their focus.

Handlers PRINT results and return None (Prism32 dispatch_capture
contract).  Every failure prints 'web: <error>' and never raises into
the host REPL.  Pure stdlib - no pip dependencies.
"""
import base64
import importlib
import importlib.util
import json
import mimetypes
import os
import re
import shlex
import socket
import threading
import time

# Prism32 plugin API (set by register()).
api = None

# -- Tunables ---------------------------------------------------------

MARIONETTE_PORT = 2828          # firefox_browser.py default
CDP_PORT = 9222                 # chrome_browser.py default
WEB_DIR = os.path.join(os.path.expanduser("~"), ".prism32", "web_agent")
IMAGE_CAP = 4 * 1024 * 1024     # embedded-base64 upload ceiling (4 MiB)
TEXT_CAP = 2000                 # printed text per item
MONITOR_DEFAULT_INTERVAL = 60.0
MONITOR_MAX_LIFETIME = 24 * 3600.0

# Generic submit-button fallbacks (any site) — the smartest guesses
# first; /web fill auto-clicks the first visible match.
SUBMIT_SELECTORS = ['input[type="submit"]', 'button[type="submit"]',
                    'form button:not([type="button"]):not([type="reset"])']

# /web find actions (the optional [action] argument).
FIND_ACTIONS = ("count", "text", "href", "value", "html", "exists",
                "click")


class SocialError(Exception):
    """Raised for any web framework failure; dispatchers print it."""


# -- Small helpers ----------------------------------------------------

def _tokens(s):
    """Shell-like tokenization (quotes keep multi-word args together)."""
    try:
        return shlex.split(s or "")
    except ValueError as exc:
        raise SocialError("bad quoting: %s" % exc)


def _is_file(path):
    try:
        return bool(path) and os.path.isfile(path)
    except OSError:
        return False


def _looks_like_url(s):
    s = s or ""
    return "://" in s or s.lower().startswith("www.")


def _embed(value):
    """JSON-encode a Python value as a JS literal (safe embedding)."""
    return json.dumps(value, ensure_ascii=True)


def _trim(text, limit=TEXT_CAP):
    text = (text or "").strip().replace("\n", " / ")
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def _field_selector(key):
    """Best-effort CSS selector for a form field key."""
    if re.match(r"^[#.\[]", key or ""):
        return key
    return '[name="%s"]' % key


def _mime_for(name):
    mime, _ = mimetypes.guess_type(name or "")
    return mime or "application/octet-stream"


def _split_quoted(rest):
    """(quoted_selector_or_None, remainder_after_selector)."""
    rest = rest or ""
    if rest[:1] in ("'", '"'):
        q = rest[0]
        end = rest.find(q, 1)
        if end != -1:
            return rest[1:end], rest[end + 1:]
        return rest[1:], ""
    return None, rest


def _split_on_dashdash(s):
    """'before -- after' -> (before, after); no '--' -> (s, None)."""
    m = re.search(r"(?:^|\s)--(?:\s|$)", s or "")
    if not m:
        return s or "", None
    return s[:m.start()], s[m.end():]


# -- Sibling plugin loading (firefox_browser / chrome_browser) --------

_SIBLINGS = {}


def _load_sibling(name):
    """Import a sibling plugin module. Preference order: (1) the HOST's
    already-loaded plugin instance when Prism32 registered it — the
    SAME module object, sharing its live Marionette connection
    (Marionette serves ONE client at a time; a second module instance
    would fight the first for the connection slot); (2) a plain import
    (plugins are loaded by path, so the directory is not always on
    sys.path); (3) from the plugin directory next to this file."""
    if name in _SIBLINGS:
        return _SIBLINGS[name]
    mod = None
    if api is not None:
        try:
            mod = getattr(api, "plugins", {}).get(name)
        except Exception:
            mod = None
    if mod is None:
        try:
            mod = importlib.import_module(name)
        except Exception:
            mod = None
    if mod is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            name + ".py")
        if not os.path.isfile(path):
            raise SocialError("cannot find %s.py next to social_agent.py "
                              "- install the browser plugin first" % name)
        spec = importlib.util.spec_from_file_location(name, path)
        if not spec or not spec.loader:
            raise SocialError("cannot load %s from %s" % (name, path))
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except Exception as exc:
            raise SocialError("error loading %s: %s" % (name, exc))
    _SIBLINGS[name] = mod
    return mod


# -- Browser detection ------------------------------------------------

def _port_open(host, port, timeout=0.4):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _same_path(a, b):
    """True when two path strings point at the same directory."""
    if not a or not b:
        return False
    try:
        return os.path.realpath(os.path.expanduser(a)) == \
               os.path.realpath(os.path.expanduser(b))
    except (OSError, ValueError, TypeError):
        return False


def _firefox_controllable():
    """True when a Firefox we are ALLOWED to drive is listening: the
    firefox_browser plugin's separate automation window, or a session
    the operator explicitly opted into ('/fox start default|<path>').

    A bare Marionette listener is NOT ours to claim — the operator's
    everyday Firefox may still be listening on 2828 (launched while the
    desktop launcher was patched, before the unpatch). Verify the live
    session's profile with one throwaway handshake before claiming it;
    on any doubt return False (never drive a browser we cannot
    identify)."""
    try:
        mod = _load_sibling("firefox_browser")
    except SocialError:
        return False
    try:
        # An in-process connection the plugin already established (e.g.
        # '/fox start' in this REPL) IS the controllable Firefox —
        # probing beside it would fail anyway (Marionette serves one
        # client at a time; a second handshake gets its socket closed).
        if getattr(mod, "_CONN", None) is not None:
            return True
        st = mod._read_state()
        port = mod._default_port()
        if not _port_open("127.0.0.1", port):
            return False
        conn = mod._Marionette("127.0.0.1", port)   # read-only peek
        try:
            live = mod._dig_profile(getattr(conn, "capabilities", {})) or ""
        finally:
            try:
                conn.close()
            except Exception:
                pass
        # 1) our separate automation window (any port)
        if _same_path(live, getattr(mod, "AUTOMATION_PROFILE", "")):
            return True
        # 2) the operator's explicit opt-ins, recorded in the plugin's
        #    state file by '/fox start default' / '/fox start <path>'
        rec_prof = st.get("profile") or ""
        if rec_prof == "default":
            is_def = getattr(mod, "_is_default_profile", None)
            return bool(live and callable(is_def) and is_def(live))
        if rec_prof and _same_path(live, rec_prof):
            return True
        return False
    except Exception:
        return False


def detect_browser():
    """'firefox' when the controllable automation Firefox is up (profile
    verified — never the operator's everyday browser), else 'chrome' if
    CDP (9222) is up, else None."""
    if _firefox_controllable():
        return "firefox"
    if _port_open("127.0.0.1", CDP_PORT):
        return "chrome"
    return None


# -- JS snippet builders (bodies run inside a function wrapper) ------

def _js_fill_fields(fields):
    """Smart generic form filler: resolve each key to an element and
    fill it.  Field lookup is site-agnostic: CSS selector, name, id,
    placeholder, aria-label, data-testid, CSS class, then <label> text.
    Handles text inputs, textareas, selects, checkboxes/radios,
    contenteditable and file inputs (reported back for path upload)."""
    return (
        "var fields = " + _embed(fields) + ";"
        "var out = {filled: [], missing: [], file: [], types: {}};"
        "function fire(el) {"
        "  try {"
        "    el.dispatchEvent(new Event('input', {bubbles: true}));"
        "    el.dispatchEvent(new Event('change', {bubbles: true}));"
        "  } catch (e) {}"
        "}"
        "function findField(key) {"
        "  var el = null;"
        "  if (/^[#.\u005b]/.test(key)) {"
        "    try { el = document.querySelector(key); } catch (e) { el = null; }"
        "    if (el) return el;"
        "  }"
        "  var sels = ['[name=\"' + key + '\"]', '#' + key,"
        "              '[id=\"' + key + '\"]',"
        "              '[placeholder=\"' + key + '\"]',"
        "              '[data-testid=\"' + key + '\"]',"
        "              '[aria-label=\"' + key + '\"]'];"
        "  for (var i = 0; i < sels.length; i++) {"
        "    try { el = document.querySelector(sels[i]); } catch (e) { el = null; }"
        "    if (el) return el;"
        "  }"
        "  // case-insensitive contains: placeholder / aria-label / name"
        "  var fields = document.querySelectorAll("
        "    'input,textarea,select,[contenteditable=\"true\"]');"
        "  var needle = key.toLowerCase();"
        "  for (var f = 0; f < fields.length; f++) {"
        "    var e = fields[f];"
        "    var ph = (e.getAttribute && e.getAttribute('placeholder') || '').toLowerCase();"
        "    var al = (e.getAttribute && e.getAttribute('aria-label') || '').toLowerCase();"
        "    var nm = (e.getAttribute && e.getAttribute('name') || '').toLowerCase();"
        "    if ((ph && ph.indexOf(needle) !== -1)"
        "        || (al && al.indexOf(needle) !== -1)"
        "        || (nm && nm.indexOf(needle) !== -1)) return e;"
        "  }"
        "  // CSS class match (key or '.'+key among classList)"
        "  for (var c = 0; c < fields.length; c++) {"
        "    var cl = fields[c].classList;"
        "    if (cl && (cl.contains(key) || cl.contains(key.replace(/^\\./, ''))))"
        "      return fields[c];"
        "  }"
        "  // <label> text -> its control"
        "  var labels = document.querySelectorAll('label');"
        "  for (var j = 0; j < labels.length; j++) {"
        "    var t = (labels[j].textContent || '').trim().toLowerCase();"
        "    if (t === key.toLowerCase()) {"
        "      var g = null;"
        "      if (labels[j].htmlFor) g = document.getElementById(labels[j].htmlFor);"
        "      if (!g) g = labels[j].querySelector('input,textarea,select');"
        "      if (g) return g;"
        "    }"
        "  }"
        "  return null;"
        "}"
        "var keys = Object.keys(fields);"
        "for (var k = 0; k < keys.length; k++) {"
        "  var key = keys[k], val = fields[key];"
        "  var el = findField(key);"
        "  if (!el) { out.missing.push(key); continue; }"
        "  var tag = (el.tagName || '').toLowerCase();"
        "  var type = (el.type || '').toLowerCase();"
        "  if (type === 'file') {"
        "    out.file.push(key); out.types[key] = 'file'; continue;"
        "  }"
        "  if (type === 'checkbox' || type === 'radio') {"
        "    el.checked = !(val === false || val === 'false'"
        "                   || val === '0' || val === '');"
        "    fire(el); out.filled.push(key); out.types[key] = type;"
        "    continue;"
        "  }"
        "  if (tag === 'select') {"
        "    var done = false;"
        "    for (var o = 0; o < el.options.length; o++) {"
        "      if (el.options[o].value === String(val)"
        "          || (el.options[o].text || '').trim() === String(val)) {"
        "        el.selectedIndex = o; done = true; break;"
        "      }"
        "    }"
        "    if (!done) el.value = String(val);"
        "    fire(el); out.filled.push(key); out.types[key] = 'select';"
        "    continue;"
        "  }"
        "  if (el.isContentEditable) {"
        "    el.innerText = String(val);"
        "    fire(el); out.filled.push(key); out.types[key] = 'contenteditable';"
        "    continue;"
        "  }"
        "  var proto = tag === 'textarea'"
        "    ? (window.HTMLTextAreaElement ? HTMLTextAreaElement.prototype : null)"
        "    : (window.HTMLInputElement ? HTMLInputElement.prototype : null);"
        "  var d = proto ? Object.getOwnPropertyDescriptor(proto, 'value') : null;"
        "  if (d && d.set) d.set.call(el, String(val));"
        "  else el.value = String(val);"
        "  fire(el); out.filled.push(key); out.types[key] = tag || 'text';"
        "}"
        "return out;"
    )


def _js_click(selector, n=1):
    """Click the nth match (1-based): scroll into view, focus, real
    click — with a synthetic mouse-event fallback so stubborn widgets
    (dropdowns, modals, custom buttons) still react."""
    return (
        "var sel = " + _embed(selector) + ";"
        "var n = " + _embed(int(n)) + ";"
        "var els = [];"
        "try { els = document.querySelectorAll(sel); } catch (e) {"
        "  return {clicked: null, error: String(e)};"
        "}"
        "if (!els.length) return {clicked: null, error: 'no element matches ' + sel};"
        "if (n < 1 || n > els.length)"
        "  return {clicked: null, error: 'only ' + els.length"
        "          + ' element(s) match ' + sel};"
        "var el = els[n - 1];"
        "try { el.scrollIntoView({block: 'center', inline: 'center'}); } catch (e) {}"
        "try { el.focus(); } catch (e) {}"
        "var ok = false;"
        "try { el.click(); ok = true; } catch (e) {}"
        "if (!ok) {"
        "  var evs = ['mouseover', 'mousedown', 'mouseup', 'click'];"
        "  for (var i = 0; i < evs.length; i++) {"
        "    try {"
        "      el.dispatchEvent(new MouseEvent(evs[i],"
        "        {bubbles: true, cancelable: true, view: window}));"
        "    } catch (e) {}"
        "  }"
        "  ok = true;"
        "}"
        "return {clicked: sel, index: n, total: els.length,"
        "        tag: (el.tagName || '').toLowerCase(),"
        "        text: (el.innerText || el.textContent || '').trim().slice(0, 80)};"
    )


def _js_type(selector, text):
    """Clear + type into any input/textarea/contenteditable.  Drives
    native value setters and fires input/change so frameworks notice."""
    return (
        "var sel = " + _embed(selector) + ";"
        "var text = " + _embed(text) + ";"
        "var el = null;"
        "try { el = document.querySelector(sel); } catch (e) { el = null; }"
        "if (!el) return {set: null, error: 'no element matches ' + sel};"
        "function fire(el) {"
        "  try {"
        "    el.dispatchEvent(new Event('input', {bubbles: true}));"
        "    el.dispatchEvent(new Event('change', {bubbles: true}));"
        "  } catch (e) {}"
        "}"
        "try { el.scrollIntoView({block: 'center'}); } catch (e) {}"
        "try { el.focus(); } catch (e) {}"
        "var value;"
        "if (el.isContentEditable) {"
        "  el.innerText = text; fire(el); value = el.innerText;"
        "} else if (el.value !== undefined) {"
        "  var tag = (el.tagName || '').toLowerCase();"
        "  var proto = tag === 'textarea'"
        "    ? (window.HTMLTextAreaElement ? HTMLTextAreaElement.prototype : null)"
        "    : (window.HTMLInputElement ? HTMLInputElement.prototype : null);"
        "  var d = proto ? Object.getOwnPropertyDescriptor(proto, 'value') : null;"
        "  if (d && d.set) d.set.call(el, text); else el.value = text;"
        "  fire(el); value = el.value;"
        "} else {"
        "  el.textContent = text; fire(el); value = el.textContent;"
        "}"
        "return {set: sel, value: String(value).slice(0, 200),"
        "        tag: (el.tagName || '').toLowerCase()};"
    )


def _js_select(selector, value):
    """Choose an option of any <select>: match by option value or
    visible text; fires change.  Falls back to setting .value."""
    return (
        "var sel = " + _embed(selector) + ";"
        "var val = " + _embed(value) + ";"
        "var el = null;"
        "try { el = document.querySelector(sel); } catch (e) { el = null; }"
        "if (!el) return {selected: null, error: 'no element matches ' + sel};"
        "if ((el.tagName || '').toLowerCase() !== 'select') {"
        "  // custom dropdown: type into it / set value generically"
        "  el.value = val;"
        "  try {"
        "    el.dispatchEvent(new Event('input', {bubbles: true}));"
        "    el.dispatchEvent(new Event('change', {bubbles: true}));"
        "  } catch (e) {}"
        "  return {selected: sel, via: 'value', value: val};"
        "}"
        "var done = false, text = '';"
        "for (var o = 0; o < el.options.length; o++) {"
        "  var opt = el.options[o];"
        "  if (opt.value === String(val)"
        "      || (opt.text || '').trim().toLowerCase()"
        "         === String(val).trim().toLowerCase()) {"
        "    el.selectedIndex = o; done = true; text = opt.text;"
        "    break;"
        "  }"
        "}"
        "if (!done) return {selected: null,"
        "    error: 'no option \"' + val + '\" in ' + sel};"
        "try {"
        "  el.dispatchEvent(new Event('input', {bubbles: true}));"
        "  el.dispatchEvent(new Event('change', {bubbles: true}));"
        "} catch (e) {}"
        "return {selected: sel, value: el.value, text: (text || '').trim()};"
    )


def _js_check(selector, checked):
    """Toggle any checkbox/radio (or set aria-checked on custom
    widgets); fires change."""
    return (
        "var sel = " + _embed(selector) + ";"
        "var want = " + _embed(bool(checked)) + ";"
        "var el = null;"
        "try { el = document.querySelector(sel); } catch (e) { el = null; }"
        "if (!el) return {checked: null, error: 'no element matches ' + sel};"
        "var type = (el.type || '').toLowerCase();"
        "if (type === 'checkbox' || type === 'radio') {"
        "  el.checked = want;"
        "} else if (el.hasAttribute && el.hasAttribute('aria-checked')) {"
        "  el.setAttribute('aria-checked', want ? 'true' : 'false');"
        "} else if (el.isContentEditable || el.value !== undefined) {"
        "  return {checked: null, error: sel + ' is not a checkbox/radio'};"
        "} else {"
        "  try { el.click(); } catch (e) {}"
        "  return {checked: sel, via: 'click'};"
        "}"
        "try {"
        "  el.dispatchEvent(new Event('input', {bubbles: true}));"
        "  el.dispatchEvent(new Event('change', {bubbles: true}));"
        "} catch (e) {}"
        "return {checked: sel, value: !!el.checked,"
        "        type: type || (el.getAttribute && el.getAttribute('role')) || ''};"
    )


def _js_submit(selector):
    """Submit any form.  The selector may be the <form>, a submit
    button, or any control inside the form — resolved generically."""
    return (
        "var sel = " + _embed(selector) + ";"
        "var el = null;"
        "try { el = document.querySelector(sel); } catch (e) { el = null; }"
        "if (!el) return {submitted: false, error: 'no element matches ' + sel};"
        "var form = null;"
        "var tag = (el.tagName || '').toLowerCase();"
        "if (tag === 'form') form = el;"
        "else if (el.form) form = el.form;"
        "else if (el.closest) { try { form = el.closest('form'); } catch (e) {} }"
        "if (form) {"
        "  if (form.requestSubmit) {"
        "    var btn = form.querySelector("
        "      'input[type=\"submit\"], button[type=\"submit\"],"
        "      button:not([type=\"button\"]):not([type=\"reset\"])');"
        "    try { form.requestSubmit(btn || undefined);"
        "      return {submitted: true, via: 'requestSubmit', form:"
        "              (form.getAttribute('id') || form.getAttribute('name') || 'form')};"
        "    } catch (e) {}"
        "  }"
        "  try { form.submit();"
        "    return {submitted: true, via: 'form.submit', form:"
        "            (form.getAttribute('id') || form.getAttribute('name') || 'form')};"
        "  } catch (e) {}"
        "}"
        "try { el.click(); return {submitted: true, via: 'click', form: null}; }"
        "catch (e) { return {submitted: false, error: String(e)}; }"
    )


def _js_read(selector=None, limit=4000):
    """Page innerText (or one element's text), capped."""
    return (
        "var sel = " + _embed(selector) + ";"
        "var limit = " + _embed(int(limit)) + ";"
        "var el = document.body;"
        "if (sel) {"
        "  try { el = document.querySelector(sel); } catch (e) { el = null; }"
        "  if (!el) return {text: null, error: 'no element matches ' + sel};"
        "}"
        "var text = (el && (el.innerText || el.textContent) || '').trim();"
        "if (text.length > limit) text = text.slice(0, limit);"
        "return {text: text, count: 1};"
    )


def _js_find(selector, action="count", limit=5):
    """Find elements; return count + samples (or act: 'click')."""
    return (
        "var sel = " + _embed(selector) + ";"
        "var action = " + _embed(action) + ";"
        "var limit = " + _embed(int(limit)) + ";"
        "var els = [];"
        "try { els = document.querySelectorAll(sel); } catch (e) {"
        "  return {count: 0, items: [], exists: false, error: String(e)};"
        "}"
        "var out = {count: els.length, items: [], exists: els.length > 0,"
        "           clicked: null};"
        "if (action === 'click') {"
        "  if (!els.length) return out;"
        "  try { els[0].scrollIntoView({block: 'center'}); } catch (e) {}"
        "  try { els[0].click(); out.clicked = sel; } catch (e) {}"
        "  out.items.push((els[0].innerText || els[0].textContent"
        "                  || '').trim().slice(0, 80));"
        "  return out;"
        "}"
        "for (var i = 0; i < els.length && out.items.length < limit; i++) {"
        "  var e = els[i];"
        "  if (action === 'href') out.items.push(e.href ||"
        "      (e.getAttribute && e.getAttribute('href')) || '');"
        "  else if (action === 'value') out.items.push(e.value || '');"
        "  else if (action === 'html') out.items.push(e.outerHTML || '');"
        "  else out.items.push((e.innerText || e.textContent"
        "                       || '').trim());"
        "}"
        "return out;"
    )


def _js_search(query):
    """Search on the CURRENT site: auto-detect the search box (name,
    placeholder, aria-label, role, type=search — any site), fill it and
    submit (Enter / requestSubmit / submit button)."""
    return (
        "var q = " + _embed(query) + ";"
        "var sels = ["
        "  'input[type=\"search\"]',"
        "  '[role=\"searchbox\"]',"
        "  'form[role=\"search\"] input',"
        "  'input[name*=\"search\" i]',"
        "  'input[name*=\"query\" i]',"
        "  'input[name=\"q\"]', 'input[name*=\"q\" i]', 'input[name*=\"s\" i]',"
        "  'input[id*=\"search\" i]',"
        "  'input[placeholder*=\"search\" i]',"
        "  'input[aria-label*=\"search\" i]',"
        "  'input[type=\"text\"]'"
        "];"
        "var el = null, via = null;"
        "for (var i = 0; i < sels.length && !el; i++) {"
        "  try {"
        "    var cand = document.querySelector(sels[i]);"
        "    if (cand && cand.offsetParent !== null"
        "        && !(cand.disabled || cand.readOnly)) {"
        "      el = cand; via = sels[i];"
        "    }"
        "  } catch (e) {}"
        "}"
        "if (!el) return {searched: false,"
        "    error: 'no search box detected on this page'};"
        "function fire(e) {"
        "  try {"
        "    e.dispatchEvent(new Event('input', {bubbles: true}));"
        "    e.dispatchEvent(new Event('change', {bubbles: true}));"
        "  } catch (err) {}"
        "}"
        "el.focus();"
        "var proto = (el.tagName || '').toLowerCase() === 'textarea'"
        "  ? (window.HTMLTextAreaElement ? HTMLTextAreaElement.prototype : null)"
        "  : (window.HTMLInputElement ? HTMLInputElement.prototype : null);"
        "var d = proto ? Object.getOwnPropertyDescriptor(proto, 'value') : null;"
        "if (d && d.set) d.set.call(el, q); else el.value = q;"
        "fire(el);"
        "var form = el.form || (el.closest ? el.closest('form') : null);"
        "var submitted = null;"
        "if (form && form.requestSubmit) {"
        "  try { form.requestSubmit(); submitted = 'requestSubmit'; } catch (e) {}"
        "}"
        "if (!submitted) {"
        "  try {"
        "    el.dispatchEvent(new KeyboardEvent('keydown',"
        "      {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));"
        "    el.dispatchEvent(new KeyboardEvent('keypress',"
        "      {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));"
        "    el.dispatchEvent(new KeyboardEvent('keyup',"
        "      {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));"
        "    submitted = 'enter';"
        "  } catch (e) {}"
        "}"
        "if (!submitted && form) {"
        "  try { form.submit(); submitted = 'form.submit'; } catch (e) {}"
        "}"
        "if (!submitted) {"
        "  var btn = form && form.querySelector("
        "    'input[type=\"submit\"], button[type=\"submit\"]');"
        "  if (btn) { try { btn.click(); submitted = 'button'; } catch (e) {} }"
        "}"
        "return {searched: true, box: via, query: q, submitted: submitted};"
    )


def _js_page_info():
    return (
        "return {url: String(location.href), title: String(document.title)};"
    )


def _js_extract(selector, attr=None, limit=50):
    return (
        "var sel = " + _embed(selector) + ";"
        "var attr = " + _embed(attr) + ";"
        "var limit = " + _embed(int(limit)) + ";"
        "var out = {items: []};"
        "var nodes = [];"
        "try { nodes = document.querySelectorAll(sel); } catch (e) {"
        "  return {items: [], error: String(e)};"
        "}"
        "for (var i = 0; i < nodes.length && out.items.length < limit; i++) {"
        "  var v = attr ? nodes[i].getAttribute(attr)"
        "               : (nodes[i].textContent || '').trim();"
        "  if (v) out.items.push(v);"
        "}"
        "return out;"
    )


def _js_snapshot(selector):
    return (
        "var sel = " + _embed(selector) + ";"
        "var nodes = [];"
        "try { nodes = document.querySelectorAll(sel); } catch (e) {}"
        "var parts = [];"
        "for (var i = 0; i < nodes.length; i++) {"
        "  parts.push((nodes[i].innerText || nodes[i].textContent || '').trim());"
        "}"
        "var text = parts.join('\\n');"
        "if (text.length > 4000) text = text.slice(0, 4000);"
        "return {count: nodes.length, text: text};"
    )


def _js_set_file(selector, name, mime, b64):
    """Assign a real File (bytes embedded base64) to a file input via
    DataTransfer - used by WebDriver:ExecuteScript (Firefox) and
    Runtime.evaluate (Chrome)."""
    return (
        "var sel = " + _embed(selector) + ";"
        "var name = " + _embed(name) + ";"
        "var mime = " + _embed(mime) + ";"
        "var b64 = " + _embed(b64) + ";"
        "var el = null;"
        "try { el = document.querySelector(sel); } catch (e) { el = null; }"
        "if (!el) return {ok: false, error: 'no file input matches ' + sel};"
        "var bin = atob(b64);"
        "var buf = new Uint8Array(bin.length);"
        "for (var i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);"
        "var file = null;"
        "try { file = new File([buf], name, {type: mime}); } catch (e) { file = null; }"
        "if (!file) return {ok: false, error: 'File constructor unavailable'};"
        "try {"
        "  var dt = new DataTransfer();"
        "  dt.items.add(file);"
        "  el.files = dt.files;"
        "} catch (e) {"
        "  return {ok: false, error: 'programmatic file assignment refused: ' + e};"
        "}"
        "el.dispatchEvent(new Event('input', {bubbles: true}));"
        "el.dispatchEvent(new Event('change', {bubbles: true}));"
        "return {ok: true, name: name, size: buf.length};"
    )


# -- Browser bridges --------------------------------------------------

class _Bridge:
    """Common surface over firefox_browser / chrome_browser."""
    name = "browser"

    def eval_body(self, body):
        raise NotImplementedError

    def navigate(self, url):
        raise NotImplementedError

    def screenshot(self, path):
        raise NotImplementedError

    def tabs(self):
        """List tabs of the automation window: [{title, url, current}]."""
        raise NotImplementedError

    def set_file(self, selector, path):
        """Upload a local file into a file input via JS
        (DataTransfer + embedded bytes)."""
        if not _is_file(path):
            raise SocialError("no such file: %s" % path)
        try:
            size = os.path.getsize(path)
        except OSError as exc:
            raise SocialError("cannot read %s: %s" % (path, exc))
        if size > IMAGE_CAP:
            raise SocialError(
                "file too large for in-page upload (%d bytes, max %d): %s"
                % (size, IMAGE_CAP, path))
        with open(path, "rb") as fh:
            raw = fh.read()
        b64 = base64.b64encode(raw).decode("ascii")
        name = os.path.basename(path)
        res = self.eval_body(_js_set_file(selector, name, _mime_for(name),
                                         b64)) or {}
        if not res.get("ok"):
            raise SocialError(res.get("error")
                              or "file upload failed for %s" % path)
        return res


class _FoxBridge(_Bridge):
    """firefox_browser (Marionette): WebDriver:ExecuteScript."""
    name = "firefox"

    def __init__(self, mod):
        self.mod = mod

    def eval_body(self, body):
        return self.mod._js("return (function(){" + body + "})();")

    def navigate(self, url):
        norm = url
        if hasattr(self.mod, "_norm_url"):
            norm = self.mod._norm_url(url)
        self.mod._call("WebDriver:Navigate", {"url": norm})
        time.sleep(0.25)
        return norm

    def screenshot(self, path):
        b64 = self.mod._call("WebDriver:TakeScreenshot",
                             {"id": None, "full": True, "hash": False,
                              "scroll": True})
        raw = base64.b64decode(b64)
        d = os.path.dirname(os.path.abspath(path))
        if d:
            os.makedirs(d, exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(raw)
        return path

    def tabs(self):
        rows = []
        handles = self.mod._call("WebDriver:GetWindowHandles") or []
        current = None
        try:
            current = self.mod._call("WebDriver:GetWindowHandle")
        except Exception:
            current = None
        for h in handles:
            try:
                # focus: False — enumeration must NEVER steal focus.
                self.mod._call("WebDriver:SwitchToWindow",
                               {"handle": h, "focus": False})
                rows.append({"title": self.mod._page_title(),
                             "url": self.mod._page_url(),
                             "current": h == current})
            except Exception as exc:
                rows.append({"title": "(unreadable: %s)" % exc, "url": "",
                             "current": h == current})
        if current:
            try:
                self.mod._call("WebDriver:SwitchToWindow",
                               {"handle": current, "focus": False})
            except Exception:
                pass
        return rows

    def set_file(self, selector, path):
        try:
            return _Bridge.set_file(self, selector, path)
        except SocialError:
            pass
        # W3C fallback: ElementSendKeys on a file input carries the
        # real filesystem path (Marionette uploads the actual file).
        if not _is_file(path):
            raise SocialError("no such file: %s" % path)
        try:
            uuid = self.mod._find_uuid(selector, wait_sec=5.0)
            self.mod._call("WebDriver:ElementSendKeys",
                           {"id": uuid, "text": path})
            return {"ok": True, "path": path, "via": "ElementSendKeys"}
        except SocialError:
            raise
        except Exception as exc:
            raise SocialError("file upload failed for %s: %s" % (path, exc))


class _ChromeBridge(_Bridge):
    """chrome_browser (CDP): Runtime.evaluate."""
    name = "chrome"

    def __init__(self, mod):
        self.mod = mod

    def eval_body(self, body):
        # chrome_browser._js natively accepts function-body style
        # scripts ('var x = …; return x') — _js_wrap wraps them itself.
        # Pre-wrapping here made _js_wrap wrap the IIFE a SECOND time,
        # and that outer wrapper had no return — every evaluation
        # silently collapsed to undefined (find/read/extract all
        # returned nothing against Chrome).
        return self.mod._js(body)

    def navigate(self, url):
        norm = url
        if hasattr(self.mod, "_norm_url"):
            norm = self.mod._norm_url(url)
        self.mod._call("Page.navigate", {"url": norm})
        wait = getattr(self.mod, "_wait_load", None)
        if callable(wait):
            try:
                wait()
            except Exception:
                time.sleep(0.25)
        else:
            time.sleep(0.25)
        return norm

    def screenshot(self, path):
        res = self.mod._call("Page.captureScreenshot", {"format": "png"})
        b64 = (res or {}).get("data", "")
        raw = base64.b64decode(b64)
        d = os.path.dirname(os.path.abspath(path))
        if d:
            os.makedirs(d, exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(raw)
        return path

    def tabs(self):
        lister = getattr(self.mod, "_list_page_targets", None)
        targets = lister() if callable(lister) else []
        cur = getattr(self.mod, "_TARGET_ID", None)
        return [{"title": t.get("title", ""), "url": t.get("url", ""),
                 "current": t.get("id") == cur} for t in targets]


_BRIDGE = None


def _get_bridge(prefer=None):
    """Auto-detect the running browser and return its bridge (cached).
    The browser plugins launch the SEPARATE automation window on these
    ports by default — the operator's main browser is never used."""
    global _BRIDGE
    if prefer in ("firefox", "chrome"):
        kind = prefer
    else:
        # Cached bridge? Return it WITHOUT re-detecting: a live
        # Marionette client is the only one served, so probing again
        # mid-session would fail against our own connection.
        if _BRIDGE is not None:
            return _BRIDGE
        kind = detect_browser()
    if kind is None:
        raise SocialError(
            "no controllable browser found - run /fox start or "
            "/chrome start (they launch the separate automation "
            "window; Marionette port %d / CDP port %d)"
            % (MARIONETTE_PORT, CDP_PORT))
    if _BRIDGE is not None and getattr(_BRIDGE, "name", "") == kind:
        return _BRIDGE
    if kind == "firefox":
        _BRIDGE = _FoxBridge(_load_sibling("firefox_browser"))
    else:
        _BRIDGE = _ChromeBridge(_load_sibling("chrome_browser"))
    return _BRIDGE


# -- Generic web interaction primitives -------------------------------
# (element interaction: click, type, select, check, upload — plus
#  page-level open/read/find/submit/search/wait)

def open_url(url, bridge=None):
    """Open any URL in the automation window.  Returns {url, title}."""
    if not (url or "").strip():
        raise SocialError("open requires a URL")
    bridge = bridge or _get_bridge()
    norm = bridge.navigate(url)
    info = bridge.eval_body(_js_page_info()) or {}
    return {"url": info.get("url") or norm,
            "title": info.get("title", "")}


def find_elements(selector, action="count", bridge=None):
    """Find elements matching any CSS selector; optionally act on them
    (action: count|text|href|value|html|exists|click)."""
    if not (selector or "").strip():
        raise SocialError("find requires a selector")
    action = (action or "count").lower()
    if action not in FIND_ACTIONS:
        raise SocialError("unknown find action '%s' - use one of: %s"
                          % (action, ", ".join(FIND_ACTIONS)))
    bridge = bridge or _get_bridge()
    res = bridge.eval_body(_js_find(selector, action)) or {}
    return {
        "selector": selector,
        "action": action,
        "count": int(res.get("count") or 0),
        "items": list(res.get("items") or []),
        "exists": bool(res.get("exists")),
        "clicked": res.get("clicked"),
    }


def click_element(selector, n=1, bridge=None):
    """Click any element (nth match, 1-based).  Handles modals and
    dropdowns: scroll into view + real click, synthetic events
    fallback."""
    if not (selector or "").strip():
        raise SocialError("click requires a selector")
    bridge = bridge or _get_bridge()
    res = bridge.eval_body(_js_click(selector, n)) or {}
    if not res.get("clicked"):
        raise SocialError(res.get("error")
                          or "click failed for %s" % selector)
    return res


def type_text(selector, text, bridge=None):
    """Clear + type into any input/textarea/contenteditable."""
    if not (selector or "").strip():
        raise SocialError("type requires a selector")
    bridge = bridge or _get_bridge()
    res = bridge.eval_body(_js_type(selector, text or "")) or {}
    if not res.get("set"):
        raise SocialError(res.get("error")
                          or "type failed for %s" % selector)
    return res


def select_option(selector, value, bridge=None):
    """Choose an option in any <select> (by value or text)."""
    if not (selector or "").strip():
        raise SocialError("select requires a selector")
    bridge = bridge or _get_bridge()
    res = bridge.eval_body(_js_select(selector, value)) or {}
    if not res.get("selected"):
        raise SocialError(res.get("error")
                          or "select failed for %s" % selector)
    return res


def set_checked(selector, checked=True, bridge=None):
    """Toggle any checkbox/radio."""
    if not (selector or "").strip():
        raise SocialError("check requires a selector")
    bridge = bridge or _get_bridge()
    res = bridge.eval_body(_js_check(selector, checked)) or {}
    if not res.get("checked") and not res.get("via"):
        raise SocialError(res.get("error")
                          or "check failed for %s" % selector)
    return res


def submit_form(selector, bridge=None):
    """Submit any form (selector: the form, its submit button, or any
    control inside it)."""
    if not (selector or "").strip():
        raise SocialError("submit requires a selector")
    bridge = bridge or _get_bridge()
    res = bridge.eval_body(_js_submit(selector)) or {}
    if not res.get("submitted"):
        raise SocialError(res.get("error")
                          or "submit failed for %s" % selector)
    return res


def read_page(selector=None, bridge=None):
    """Read the current page's text (or one element's text)."""
    bridge = bridge or _get_bridge()
    res = bridge.eval_body(_js_read(selector)) or {}
    if selector and res.get("text") is None:
        raise SocialError(res.get("error")
                          or "read failed for %s" % selector)
    return res.get("text") or ""


def upload_file(selector, path, bridge=None):
    """Upload a local file to any file input."""
    if not (selector or "").strip():
        raise SocialError("upload requires a selector")
    if not _is_file(path):
        raise SocialError("no such file: %s" % path)
    bridge = bridge or _get_bridge()
    return bridge.set_file(selector, path)


def wait_for(selector, timeout=10.0, bridge=None):
    """Wait until a (dynamically inserted) element appears."""
    if not (selector or "").strip():
        raise SocialError("wait requires a selector")
    bridge = bridge or _get_bridge()
    start = time.time()
    timeout = max(0.0, float(timeout))
    while True:
        found = bridge.eval_body(
            "return document.querySelector(" + _embed(selector)
            + ") !== null;")
        if found:
            return {"found": True, "waited": time.time() - start}
        if time.time() - start >= timeout:
            return {"found": False, "waited": time.time() - start}
        time.sleep(0.3)


def run_js(script, bridge=None):
    """Execute JS on the current page (use 'return' for a value)."""
    if not (script or "").strip():
        raise SocialError("js requires a script")
    bridge = bridge or _get_bridge()
    return bridge.eval_body(script)


def site_search(query, bridge=None):
    """Search on the CURRENT site: auto-detects the site's search box
    (name/placeholder/aria-label/role/type) and submits the query."""
    if not (query or "").strip():
        raise SocialError("search requires a query")
    bridge = bridge or _get_bridge()
    res = bridge.eval_body(_js_search(query)) or {}
    if not res.get("searched"):
        raise SocialError(res.get("error") or "search failed")
    return res


# -- One-shot page operations (open URL first) ------------------------

def fill_form(url, fields, submit=True, bridge=None):
    """Fill (and optionally submit) any form on `url`.

    fields: dict of key=value pairs where key is matched against the
    input's name, id, placeholder, label text, aria/data-test
    attributes, CSS class - or is itself a CSS selector.  Handles text
    inputs, textareas, selects, checkboxes, contenteditable and file
    uploads (file values must be local paths).  Returns a report dict
    with 'filled' / 'missing' / 'file' key lists.
    """
    if not fields:
        raise SocialError("fill_form requires at least one field=value pair")
    bridge = bridge or _get_bridge()
    bridge.navigate(url)
    res = bridge.eval_body(_js_fill_fields(fields)) or {}
    report = {
        "url": url,
        "filled": list(res.get("filled") or []),
        "missing": list(res.get("missing") or []),
        "file": list(res.get("file") or []),
    }
    for key in report["file"]:
        val = fields.get(key)
        if val and _is_file(val):
            bridge.set_file(_field_selector(key), val)
        elif val:
            raise SocialError("file field '%s': no such file: %s"
                              % (key, val))
    if submit:
        click = bridge.eval_body(_js_click_first(SUBMIT_SELECTORS)) or {}
        report["submitted"] = bool(click.get("clicked"))
        report["submit_selector"] = click.get("clicked")
    return report


def _js_click_first(selectors):
    return (
        "var sels = " + _embed(selectors) + ";"
        "for (var i = 0; i < sels.length; i++) {"
        "  var el = null;"
        "  try { el = document.querySelector(sels[i]); } catch (e) { el = null; }"
        "  if (el) {"
        "    try { el.click(); } catch (e) {}"
        "    return {clicked: sels[i]};"
        "  }"
        "}"
        "return {clicked: null};"
    )


def extract_data(url, selector, attr=None, limit=50, bridge=None):
    """Open `url` and extract text (or an attribute) from every node
    matching `selector`.  Returns the list of strings."""
    bridge = bridge or _get_bridge()
    bridge.navigate(url)
    res = bridge.eval_body(_js_extract(selector, attr, limit)) or {}
    return list(res.get("items") or [])


def web_screenshot(path=None, url=None, bridge=None):
    """Screenshot the current page (or `url` when given) to `path`
    (default: ~/.prism32/web_agent/shot_<ts>.png)."""
    bridge = bridge or _get_bridge()
    if url:
        bridge.navigate(url)
    if not path:
        os.makedirs(WEB_DIR, exist_ok=True)
        path = os.path.join(WEB_DIR,
                            "shot_%s.png" % time.strftime("%Y%m%d_%H%M%S"))
    else:
        d = os.path.dirname(os.path.abspath(path))
        if d:
            os.makedirs(d, exist_ok=True)
    bridge.screenshot(path)
    return path


# -- Monitor (watch a selector for changes) ---------------------------

_MONITORS = {}


class _Monitor:
    """Polls a CSS selector on `url` and reports changes."""

    def __init__(self, name, url, selector, interval,
                 bridge_factory=None):
        self.name = name
        self.url = url
        self.selector = selector
        self.interval = float(interval)
        self._bridge_factory = bridge_factory or _get_bridge
        self._baseline = None
        self._stop = threading.Event()
        self.thread = None
        self.changes = 0

    def check(self):
        """One snapshot; returns (status, snapshot) where status is
        'baseline' (first look), 'same' or 'changed'."""
        bridge = self._bridge_factory()
        bridge.navigate(self.url)
        snap = bridge.eval_body(_js_snapshot(self.selector)) or {}
        snap = {"count": snap.get("count", 0), "text": snap.get("text", "")}
        if self._baseline is None:
            self._baseline = snap
            return "baseline", snap
        if snap != self._baseline:
            self._baseline = snap
            return "changed", snap
        return "same", snap

    def start(self):
        self.check()          # seed the baseline synchronously
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return self

    def _run(self):
        started = time.time()
        while not self._stop.wait(self.interval):
            if time.time() - started > MONITOR_MAX_LIFETIME:
                print("web: monitor '%s' reached max lifetime, stopping"
                      % self.name)
                break
            try:
                status, snap = self.check()
            except Exception as exc:
                print("web: monitor error: %s" % exc)
                break
            if status == "changed":
                self.changes += 1
                print("web: monitor '%s' detected change: %s"
                      % (self.name, _trim(str(snap), 300)))

    def stop(self):
        self._stop.set()


def start_monitor(url, selector, interval=MONITOR_DEFAULT_INTERVAL):
    name = "%s|%s" % (url, selector)
    if name in _MONITORS:
        _MONITORS[name].stop()
    mon = _Monitor(name, url, selector, interval)
    _MONITORS[name] = mon
    mon.start()
    return mon


def stop_monitor(name=None):
    """Stop one monitor (name substring) or all of them."""
    stopped = []
    for key in list(_MONITORS):
        if name and name not in key:
            continue
        _MONITORS[key].stop()
        stopped.append(key)
        del _MONITORS[key]
    return stopped


# -- Argument parsing -------------------------------------------------

def parse_fields(tokens):
    """['name=Ada', ...] -> {'name': 'Ada', ...} (value may contain '=')."""
    out = {}
    for tok in tokens:
        if "=" not in tok:
            raise SocialError("bad field '%s' - expected key=value" % tok)
        key, val = tok.split("=", 1)
        key = key.strip()
        if not key:
            raise SocialError("bad field '%s' - empty key" % tok)
        out[key] = val
    return out


def parse_web_fill(rest):
    """<form_url> <k=v>... -> dict."""
    tokens = _tokens(rest)
    if len(tokens) < 2:
        raise SocialError("usage: /web fill <form_url> "
                          "<field1=value1> <field2=value2> ...")
    url = tokens[0]
    if "=" in url:
        raise SocialError("first argument must be the form URL")
    return {"url": url, "fields": parse_fields(tokens[1:])}


def parse_web_extract(rest):
    """<url> <css_selector> [attr] -> dict."""
    tokens = _tokens(rest)
    if len(tokens) < 2:
        raise SocialError("usage: /web extract <url> <css_selector> [attr]")
    return {"url": tokens[0], "selector": tokens[1],
            "attr": tokens[2] if len(tokens) > 2 else None}


def parse_web_monitor(rest):
    """<url> <css_selector> [interval_seconds] -> dict."""
    tokens = _tokens(rest)
    if len(tokens) < 2:
        raise SocialError("usage: /web monitor <url> <css_selector> "
                          "[interval_seconds]")
    interval = MONITOR_DEFAULT_INTERVAL
    if len(tokens) > 2:
        raw = tokens[2].rstrip("sS")
        try:
            interval = float(raw)
        except ValueError:
            raise SocialError("bad interval '%s' - seconds expected"
                              % tokens[2])
        if interval <= 0:
            raise SocialError("interval must be positive")
    return {"url": tokens[0], "selector": tokens[1], "interval": interval}


def parse_web_screenshot(rest):
    """[path] (current page) or [url] [path] -> dict."""
    tokens = _tokens(rest)
    if not tokens:
        return {"url": None, "path": None}
    if len(tokens) == 1:
        if _looks_like_url(tokens[0]):
            return {"url": tokens[0], "path": None}
        return {"url": None, "path": tokens[0]}
    return {"url": tokens[0], "path": tokens[1]}


def parse_web_type(rest):
    """<selector> <text...> -> dict ('--' or quotes may separate)."""
    quoted, tail = _split_quoted(rest)
    if quoted is not None:
        before, after = _split_on_dashdash(tail)
        text = after if after is not None else before
        return {"selector": quoted, "text": (text or "").strip()}
    before, after = _split_on_dashdash(rest or "")
    if after is not None:
        return {"selector": before.strip(), "text": after.strip()}
    tokens = (rest or "").split(None, 1)
    if not tokens:
        raise SocialError("usage: /web type <selector> <text...>")
    return {"selector": tokens[0],
            "text": tokens[1] if len(tokens) > 1 else ""}


def parse_web_find(rest):
    """<selector> [action] -> dict."""
    tokens = _tokens(rest)
    if not tokens:
        raise SocialError("usage: /web find <selector> "
                          "[count|text|href|value|html|exists|click]")
    action = "count"
    if len(tokens) > 1 and tokens[-1].lower() in FIND_ACTIONS:
        action = tokens[-1].lower()
        tokens = tokens[:-1]
    return {"selector": " ".join(tokens), "action": action}


# -- Command handlers (each PRINTS, returns None) --------------------

def _web_open(rest):
    url = (rest or "").strip()
    if not url:
        print("web: usage: /web open <url>")
        return
    info = open_url(url)
    print("web: opened %s" % info["url"])
    if info.get("title"):
        print("  title: %s" % info["title"])


def _web_find(rest):
    if not (rest or "").strip():
        print("web: usage: /web find <selector> "
              "[count|text|href|value|html|exists|click]")
        return
    args = parse_web_find(rest)
    res = find_elements(args["selector"], args["action"])
    if res["action"] == "click":
        if res["clicked"]:
            print("web: clicked first match of '%s'" % res["selector"])
        else:
            print("web: nothing to click for '%s'" % res["selector"])
        return
    if res["action"] == "exists":
        print("web: '%s' %s" % (res["selector"],
                                "EXISTS" if res["exists"] else "not found"))
        return
    print("web: %d match(es) for '%s' (%s)"
          % (res["count"], res["selector"], res["action"]))
    for i, item in enumerate(res["items"], 1):
        print("  %d. %s" % (i, _trim(str(item))))
    if res["count"] > len(res["items"]):
        print("  [... %d more]"
              % (res["count"] - len(res["items"])))


def _web_click(rest):
    arg = (rest or "").strip()
    if not arg:
        print("web: usage: /web click <selector>")
        return
    tokens = arg.split()
    n = 1
    sel = arg
    if tokens[-1].isdigit() and len(tokens) > 1:
        n = int(tokens[-1])
        sel = arg.rsplit(None, 1)[0]
    res = click_element(sel, n)
    print("web: clicked '%s' (match %d of %d, %s)"
          % (sel, res.get("index", n), res.get("total", 1),
             res.get("tag", "?")))
    if res.get("text"):
        print("  text: %s" % _trim(res["text"], 120))


def _web_type(rest):
    if not (rest or "").strip():
        print("web: usage: /web type <selector> <text...>")
        return
    args = parse_web_type(rest)
    res = type_text(args["selector"], args["text"])
    print("web: typed into '%s' — value now: %s"
          % (args["selector"], _trim(str(res.get("value", "")), 300)))


def _web_select(rest):
    tokens = _tokens(rest)
    if len(tokens) < 2:
        print("web: usage: /web select <selector> <option>")
        return
    res = select_option(tokens[0], " ".join(tokens[1:]))
    print("web: selected '%s' in '%s' (%s)"
          % (res.get("text") or res.get("value"), tokens[0],
             res.get("via", "select")))


def _web_check(rest):
    tokens = _tokens(rest)
    if not tokens:
        print("web: usage: /web check <selector> [on|off]")
        return
    sel = tokens[0]
    want = True
    if len(tokens) > 1:
        want = tokens[1].lower() not in ("off", "false", "0", "no", "uncheck")
    res = set_checked(sel, want)
    print("web: %s '%s' -> %s"
          % ("checked" if want else "unchecked", sel,
             res.get("value", res.get("via", "?"))))


def _web_submit(rest):
    sel = (rest or "").strip()
    if not sel:
        print("web: usage: /web submit <selector>")
        return
    res = submit_form(sel)
    print("web: form submitted via %s (%s)"
          % (res.get("via", "?"), res.get("form") or sel))


def _web_read(rest):
    sel = (rest or "").strip() or None
    text = read_page(sel)
    if sel:
        print("web: text of '%s':" % sel)
    else:
        print("web: page text:")
    print(_trim(text, TEXT_CAP) if text else "(empty)")


def _web_extract(rest):
    args = parse_web_extract(rest)
    items = extract_data(args["url"], args["selector"], attr=args["attr"])
    print("web: %d item(s) from '%s' on %s"
          % (len(items), args["selector"], args["url"]))
    for i, item in enumerate(items, 1):
        print("  %d. %s" % (i, _trim(item)))


def _web_fill(rest):
    args = parse_web_fill(rest)
    report = fill_form(args["url"], args["fields"], submit=True)
    filled = report.get("filled") or []
    missing = report.get("missing") or []
    files = report.get("file") or []
    print("web: filled %d field(s): %s"
          % (len(filled), ", ".join(filled) if filled else "(none)"))
    if missing:
        print("web: missing field(s): %s" % ", ".join(missing))
    if files:
        print("web: file field(s) uploaded: %s" % ", ".join(files))
    if report.get("submitted"):
        print("web: form submitted via '%s'"
              % (report.get("submit_selector") or "?"))
    else:
        print("web: form filled but no submit button was found")


def _web_upload(rest):
    tokens = _tokens(rest)
    if len(tokens) < 2:
        print("web: usage: /web upload <selector> <file_path>")
        return
    sel, path = tokens[0], " ".join(tokens[1:])
    res = upload_file(sel, path)
    print("web: uploaded %s into '%s'" % (path, sel))
    if res.get("size"):
        print("  size: %s bytes" % res["size"])


def _web_screenshot(rest):
    args = parse_web_screenshot(rest)
    path = web_screenshot(args["path"], url=args["url"])
    print("web: screenshot saved: %s" % path)


def _web_tabs(rest):
    bridge = _get_bridge()
    rows = bridge.tabs()
    print("web: %d tab(s)" % len(rows))
    for i, r in enumerate(rows, 1):
        mark = "*" if r.get("current") else " "
        print(" %s %d. %s" % (mark, i, _trim(r.get("title", ""), 80)))
        print("      %s" % r.get("url", ""))


def _web_wait(rest):
    rest = (rest or "").strip()
    if not rest:
        print("web: usage: /web wait <selector> [timeout_sec]")
        return
    quoted, tail = _split_quoted(rest)
    timeout = 10.0
    if quoted is not None:
        sel = quoted
        words = tail.split()
        if words:
            try:
                timeout = max(0.0, float(words[-1]))
            except ValueError:
                print("web: bad timeout '%s'" % words[-1])
                return
    else:
        words = tail.split()
        if not words:
            print("web: usage: /web wait <selector> [timeout_sec]")
            return
        try:
            timeout = max(0.0, float(words[-1]))
            sel = tail.rsplit(None, 1)[0]
        except ValueError:
            sel = tail
    res = wait_for(sel, timeout)
    if res["found"]:
        print("web: '%s' appeared after %.1fs" % (sel, res["waited"]))
    else:
        print("web: '%s' NOT found within %.0fs" % (sel, timeout))


def _web_js(rest):
    script = (rest or "").strip()
    if not script:
        print("web: usage: /web js <javascript>")
        return
    value = run_js(script)
    try:
        printed = json.dumps(value, ensure_ascii=False, indent=None,
                             default=str)
    except (TypeError, ValueError):
        printed = str(value)
    print(printed if printed.strip() else "(no result)")


def _web_search(rest):
    query = (rest or "").strip()
    if not query:
        print("web: usage: /web search <query>")
        return
    res = site_search(query)
    print("web: searched this site for '%s' (box: %s, submit: %s)"
          % (query, res.get("box") or "?", res.get("submitted") or "?"))
    info = _get_bridge().eval_body(_js_page_info()) or {}
    if info.get("title"):
        print("  title: %s" % info["title"])


def _web_monitor(rest):
    rest = (rest or "").strip()
    if not rest:
        print("web: usage: /web monitor <url> <selector> [interval]"
              " | /web monitor stop | /web monitor status")
        return
    first = rest.split(None, 1)[0].lower()
    if first == "stop":
        tail = rest.split(None, 1)
        name = tail[1].strip() if len(tail) > 1 else None
        stopped = stop_monitor(name)
        print("web: stopped %d monitor(s)" % len(stopped))
        return
    if first == "status":
        if not _MONITORS:
            print("web: no monitors running")
            return
        print("web: %d monitor(s) running" % len(_MONITORS))
        for key, mon in _MONITORS.items():
            print("  %s - every %.0fs, %d change(s) so far"
                  % (key, mon.interval, mon.changes))
        return
    args = parse_web_monitor(rest)
    start_monitor(args["url"], args["selector"], args["interval"])
    print("web: monitor started - %s '%s' every %.0fs (stop with "
          "/web monitor stop)" % (args["url"], args["selector"],
                                  args["interval"]))


def _web_help(rest):
    print("""web — generic automation for ANY website (isolated browser window)
  /web open <url>                     open any URL
  /web find <selector> [action]       find elements; action is one of
                                      count|text|href|value|html|
                                      exists|click (acts on first match)
  /web click <selector> [n]           click the nth match (modal- and
                                      dropdown-safe)
  /web type <selector> <text>         clear + type into any input
                                      (quote selectors with spaces)
  /web select <selector> <option>     choose a <select> option (value
                                      or visible text)
  /web check <selector> [on|off]      toggle any checkbox/radio
  /web submit <selector>              submit any form (form or button)
  /web read [selector]                read page text or one element
  /web extract <url> <css> [attr]     extract data from any page
  /web fill <url> <field=value> ...   fill any form — fields auto-match
                                      name/id/placeholder/label/
                                      aria-label/data-testid/CSS class;
                                      file fields take local paths
  /web upload <selector> <file_path>  upload to any file input
  /web screenshot [path]              screenshot the current page
  /web tabs                           list tabs (current marked *)
  /web wait <selector> [timeout]      wait for dynamic content
  /web js <javascript>                execute JS ('return' for values)
  /web search <query>                 search THIS site (search box is
                                      auto-detected on any site)
  /web monitor <url> <css> [interval] watch for changes (default 60s)
  /web monitor stop|status            manage watchers
  tips: works on ANY website — forums, admin panels, shops, search
  engines, social sites.  Browsing runs in the separate automation
  window (never your main browser / focus).  Quote selectors that
  contain spaces: /web type "div.note textarea" hello world""")


# -- Dispatch tables + handlers ---------------------------------------

_WEB_SUBS = {
    "open": _web_open,
    "go": _web_open,
    "nav": _web_open,
    "navigate": _web_open,
    "find": _web_find,
    "click": _web_click,
    "type": _web_type,
    "select": _web_select,
    "check": _web_check,
    "uncheck": _web_check,
    "submit": _web_submit,
    "read": _web_read,
    "extract": _web_extract,
    "fill": _web_fill,
    "upload": _web_upload,
    "screenshot": _web_screenshot,
    "shot": _web_screenshot,
    "tabs": _web_tabs,
    "wait": _web_wait,
    "js": _web_js,
    "search": _web_search,
    "monitor": _web_monitor,
    "help": _web_help,
}


def cmd_web(args_str, history, cmd_log):
    """Handler the Prism32 loader calls: (args_str, history, cmd_log).
    PRINTS its result and returns None (dispatch_capture contract).
    THE single entry point of the generic web framework."""
    try:
        rest = (args_str or "").strip()
        if not rest or rest.lower() in ("help", "?"):
            _web_help("")
            return
        tokens = rest.split(None, 1)
        sub = tokens[0].lower()
        sub_rest = tokens[1] if len(tokens) > 1 else ""
        handler = _WEB_SUBS.get(sub)
        if handler is not None:
            handler(sub_rest)
            return
        # Graceful merge with web_scraper: a bare URL (or anything that
        # is not one of our subcommands) goes to /scrape when present.
        scrape = None
        if api is not None:
            try:
                scrape = api.registry.get("scrape")
            except Exception:
                scrape = None
        if scrape is not None and getattr(scrape, "handler", None):
            scrape.handler(rest, history, cmd_log)
            return
        print("web: unknown subcommand '%s' - try /web help" % sub)
    except KeyboardInterrupt:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        print("web: %s" % exc)


# -- Registration -----------------------------------------------------

ADVERTISEMENT = (
    "[social_agent] /web — GENERIC web automation for ANY website "
    "(forums, admin panels, shops, search engines, social sites) over "
    "the SEPARATE automation browser window (your everyday browsing and "
    "focus are never disturbed). No site-specific commands: /web open "
    "<url>, /web find <css> [count|text|href|value|html|exists|click], "
    "/web click <css>, /web type <css> <text>, /web select <css> "
    "<option>, /web check <css> [on|off], /web submit <css>, /web read "
    "[css], /web extract <url> <css> [attr], /web fill <url> <k=v>... "
    "(smart form detection: name/id/placeholder/label/aria-label/"
    "class), /web upload <css> <file>, /web screenshot [path], /web "
    "tabs, /web wait <css> [sec], /web js <script>, /web search <query> "
    "(auto-detects any site's search box), /web monitor <url> <css> "
    "[interval]. Auto-detects Firefox (Marionette 2828) vs Chrome (CDP "
    "9222). Handles modals, dropdowns and dynamic content. Run /web "
    "help. Failures print 'web: <error>' and never break the session."
)


def register(plugin_api):
    global api
    api = plugin_api
    api.registry.register(
        "web", cmd_web,
        aliases=["site", "page"],
        description="Generic web automation for ANY site: open, click, "
                    "type, fill forms, extract, search, monitor",
        category="Web Automation",
    )
    api.inject_context(ADVERTISEMENT)


def on_boot(api_ref):
    """Re-assert /web after all plugins load (web_scraper also claims
    the 'web' alias and loads later, alphabetically).  Unknown /web
    subcommands still delegate to /scrape — see cmd_web."""
    api_ref.registry.register(
        "web", cmd_web,
        aliases=["site", "page"],
        description="Generic web automation for ANY site: open, click, "
                    "type, fill forms, extract, search, monitor",
        category="Web Automation",
    )
    api_ref.inject_context(ADVERTISEMENT)
