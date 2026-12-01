"""Independent, synthetic Chrome capability probe. No application sources or secrets."""
import json
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright, expect

CONTROL = """<!doctype html><meta charset="utf-8"><title>Synthetic controller</title>
<button id="launch" disabled>Open external display</button>
<button id="increment">Increment</button><output id="count">0</output>
<pre id="status">initializing</pre>
<script>
const status=document.querySelector('#status'), launch=document.querySelector('#launch');
let details, target, popup, serial=0, count=0;
const channel=new BroadcastChannel('synthetic-display-probe');
window.probe={events:0,launches:0,report:null};
function refresh(){
  target=details.screens.find(s=>s.label==='Synthetic external');
  launch.disabled=!target;
  if(!target){if(popup&&!popup.closed)popup.close();status.textContent='no external display';}
  else status.textContent='ready';
}
(async()=>{
  try{
    details=await getScreenDetails();
    details.addEventListener('screenschange',()=>{window.probe.events++;refresh()});
    refresh();
  }catch(e){status.textContent='window-management rejected: '+e.name;}
})();
launch.onclick=()=>{
  if(!target || (popup&&!popup.closed))return;
  window.probe.launches++;
  window.probe.report=null;
  status.textContent='opening';
  serial++;
  const u=new URL('/audience',location.href);
  u.searchParams.set('serial',serial);
  const x=target.availLeft+50,y=target.availTop+50;
  popup=window.open('about:blank','_blank','popup=yes,left='+x+',top='+y+',width=600,height=400');
  if(!popup){status.textContent='popup blocked';return;}
  popup.moveTo(x,y);popup.resizeTo(600,400);
  popup.location.replace(u.href);
};
window.addEventListener('message',e=>{
  if(e.origin!==location.origin||e.source!==popup||e.data?.serial!==serial)return;
  window.probe.report=e.data;
  status.textContent=e.data.result;
  if(e.data.result==='fullscreen')channel.postMessage(count);
});
document.querySelector('#increment').onclick=()=>{
  document.querySelector('#count').textContent=++count;channel.postMessage(count);
};
</script>"""

AUDIENCE = """<!doctype html><meta charset="utf-8"><title>Synthetic audience</title>
<button id="manual" hidden>Manual fullscreen</button><output id="count">0</output>
<script>
const serial=Number(new URL(location.href).searchParams.get('serial'));
const manual=document.querySelector('#manual');
const channel=new BroadcastChannel('synthetic-display-probe');
channel.onmessage=e=>document.querySelector('#count').textContent=e.data;
let target,details;
window.probe={attempts:[],clicks:0};
document.addEventListener('click',()=>window.probe.clicks++,true);
function send(result,extra={}){
  opener.postMessage({serial,result,...extra},location.origin);
}
async function request(){
  const activation=navigator.userActivation.isActive;
  window.probe.attempts.push(activation);
  try{
    await document.documentElement.requestFullscreen({screen:target,navigationUI:'hide'});
    if(!document.fullscreenElement)throw Error('Missing fullscreen element');
    const end=Date.now()+3000;
    while(details.currentScreen.left!==target.left&&Date.now()<end)await new Promise(r=>setTimeout(r,50));
    send('fullscreen',{activation,clicks:window.probe.clicks,
      screen:details.currentScreen.left,full:Boolean(document.fullscreenElement),
      width:innerWidth,height:innerHeight});
    manual.hidden=true;
  }catch(e){
    manual.hidden=false;
    send('fullscreen rejected',{activation,clicks:window.probe.clicks,error:e.name});
  }
}
manual.onclick=request;
(async()=>{
  try{
    details=await getScreenDetails();
    target=details.screens.find(s=>s.label==='Synthetic external');
    if(!target)throw Error('External screen missing');
    const end=Date.now()+3000;
    while(details.currentScreen.left!==target.left&&Date.now()<end)await new Promise(r=>setTimeout(r,50));
    if(details.currentScreen.left!==target.left)throw Error('Window placement mismatch');
    // Explicitly wait beyond transient activation. No automation interacts with
    // this page until the controller receives the outcome of this request.
    await new Promise(r=>setTimeout(r,6000));
    await request();
  }catch(e){send('setup failed',{error:String(e)});}
})();
</script>"""

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        page = urlparse(self.path).path
        if page not in ("/", "/audience"):
            self.send_error(404)
            return
        body = (CONTROL if page == "/" else AUDIENCE).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Permissions-Policy", "window-management=(self), fullscreen=(self)")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print("PASS:", message, flush=True)

def set_permission(root, cid, origin, name, setting, **extras):
    root.send("Browser.setPermission", {
        "permission": {"name": name, **extras},
        "setting": setting, "origin": origin, "browserContextId": cid
    })

def probe(p, origin, side, automatic, geometry, width=1280, height=720):
    browser = p.chromium.launch(channel="chrome", headless=True,
        ignore_default_args=["--disable-popup-blocking"])
    try:
        context = browser.new_context(no_viewport=True)
        control = context.new_page()
        root = browser.new_browser_cdp_session()
        cdp = context.new_cdp_session(control)
        cid = root.send("Target.getBrowserContexts")["browserContextIds"][0]
        print("Chrome:", json.dumps(root.send("Browser.getVersion")), flush=True)
        set_permission(root, cid, origin, "window-management", "granted")
        set_permission(root, cid, origin, "fullscreen",
            "granted" if automatic else "denied", allowWithoutGesture=True)
        initial = cdp.send("Emulation.getScreenInfos")["screenInfos"]
        check(len(initial) == 1, "initial single virtual screen")
        primary = initial[0]
        control.goto(origin)
        expect(control.locator("#status")).to_have_text("no external display")
        expect(control.locator("#launch")).to_be_disabled()
        check(control.evaluate("async()=> (await navigator.permissions.query({name:'window-management'})).state") == "granted",
            "window-management permission granted")
        check(control.evaluate("async()=> (await navigator.permissions.query({name:'fullscreen',allowWithoutGesture:true})).state") == ("granted" if automatic else "denied"),
            "requested automatic fullscreen permission state")
        primary_left = control.evaluate("async()=> (await getScreenDetails()).currentScreen.left")
        primary_width = control.evaluate("async()=> (await getScreenDetails()).currentScreen.width")
        left = primary_left + primary_width if side == "right" else primary_left - width
        def add_screen():
            return cdp.send("Emulation.addScreen", {
                "left": left, "top": 0, "width": width, "height": height,
                "label": "Synthetic external", "isInternal": False
            })["screenInfo"]
        external = add_screen()
        expect(control.locator("#status")).to_have_text("ready")
        check(control.evaluate("probe.events") >= 1, "real screenschange event on attach")

        def launch(expected):
            with context.expect_page(timeout=10000) as opened:
                control.locator("#launch").click()
            audience = opened.value
            # Only inspect controller until the unassisted audience request resolves.
            expect(control.locator("#status")).to_have_text(expected, timeout=25000)
            report = control.evaluate("probe.report")
            print("Audience report:", json.dumps(report), flush=True)
            check(report["activation"] is False and report["clicks"] == 0,
                "automatic request made without transient activation or audience clicks")
            check(len(context.pages) == 2, "one controller and one distinct audience window")
            return audience, report

        audience, report = launch("fullscreen" if automatic else "fullscreen rejected")
        if not automatic:
            check(not audience.evaluate("Boolean(document.fullscreenElement)"),
                "denied automatic fullscreen does not enter fullscreen")
            expect(audience.locator("#manual")).to_be_visible()
            audience.locator("#manual").click()
            expect(control.locator("#status")).to_have_text("fullscreen", timeout=10000)
            report = control.evaluate("probe.report")
            check(report["clicks"] == 1, "explicit audience gesture is valid fallback")
        check(report["full"] and report["screen"] == left, "real Fullscreen API on selected display")
        check(audience.evaluate("Boolean(document.fullscreenElement)"), "audience fullscreen element exists")
        check(not control.evaluate("Boolean(document.fullscreenElement)"), "controller remains windowed")
        check(control.evaluate("async()=> (await getScreenDetails()).currentScreen.left") == primary_left,
            "controller remains on original display")
        check(audience.evaluate("async()=> (await getScreenDetails()).currentScreen.left") == left,
            "audience remains on selected display")
        geometry_probe(audience, context, width, height, geometry, f"{side}-{height}-{'automatic' if automatic else 'manual'}")
        control.locator("#increment").click()
        expect(audience.locator("#count")).to_have_text("1")
        check(audience.evaluate("Boolean(document.fullscreenElement)"),
            "controller remains usable while audience stays fullscreen")

        if automatic:
            cdp.send("Emulation.removeScreen", {"screenId": external["id"]})
            expect(control.locator("#status")).to_have_text("no external display")
            expect(control.locator("#launch")).to_be_disabled()
            if not audience.is_closed():
                audience.wait_for_event("close", timeout=10000)
            check(audience.is_closed(), "screen removal observed; stale audience closed by controller")
            external = add_screen()
            expect(control.locator("#status")).to_have_text("ready")
            audience, report = launch("fullscreen")
            check(report["screen"] == left and report["full"], "one-click relaunch after reconnect")
            geometry_probe(audience, context, width, height, geometry, f"{side}-{height}-reconnect")
            expect(audience.locator("#count")).to_have_text("1")
            check(control.evaluate("probe.launches") == 2, "two operator launches, no duplicate windows")
        print("CASE PASS:", side, width, height, "automatic", automatic, flush=True)
    finally:
        browser.close()

def geometry_probe(audience, context, width, height, geometry, label):
    # The fullscreen promise and window geometry may settle at different times.
    # Measure after the no-activation result, never use CDP to resize the popup.
    cdp = context.new_cdp_session(audience)
    measure = """() => ({
      full: Boolean(document.fullscreenElement),
      innerWidth, innerHeight, outerWidth, outerHeight,
      viewportWidth: visualViewport.width, viewportHeight: visualViewport.height,
      elementWidth: document.documentElement.getBoundingClientRect().width,
      elementHeight: document.documentElement.getBoundingClientRect().height,
      screenWidth: screen.width, screenHeight: screen.height,
      screenX, screenY, devicePixelRatio
    })"""
    samples = []
    matched = False
    for _ in range(5):
        snapshot = audience.evaluate(measure)
        try:
            window = cdp.send("Browser.getWindowForTarget")
            snapshot["browserBounds"] = window["bounds"]
        except Exception as exc:
            snapshot["browserBoundsError"] = str(exc)
        samples.append(snapshot)
        matched = snapshot["full"] and all(
            abs(snapshot[k] - desired) <= 2
            for k, desired in [
                ("innerWidth", width), ("innerHeight", height),
                ("viewportWidth", width), ("viewportHeight", height),
                ("elementWidth", width), ("elementHeight", height)]
        )
        if matched:
            break
        audience.wait_for_timeout(1000)
    geometry[label] = "PASS" if matched else "FAIL"
    print("GEOMETRY:", label, json.dumps(samples), flush=True)
    print("SCREEN FILL:", label, geometry[label], flush=True)

def management_denied(p, origin):
    browser = p.chromium.launch(channel="chrome", headless=True)
    try:
        context = browser.new_context(no_viewport=True)
        control = context.new_page()
        root = browser.new_browser_cdp_session()
        cid = root.send("Target.getBrowserContexts")["browserContextIds"][0]
        set_permission(root, cid, origin, "window-management", "denied")
        control.goto(origin)
        expect(control.locator("#status")).to_contain_text("window-management rejected")
        expect(control.locator("#launch")).to_be_disabled()
        check(len(context.pages) == 1, "denied screen access prevents projection launch")
    finally:
        browser.close()

def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    origin = "http://127.0.0.1:" + str(server.server_port)
    results = {}
    geometry = {}
    try:
        with sync_playwright() as p:
            cases = [
                ("right-720p-automatic", lambda: probe(p, origin, "right", True, geometry)),
                ("left-1080p-automatic", lambda: probe(p, origin, "left", True, geometry, 1920, 1080)),
                ("automatic-denied-manual-fallback", lambda: probe(p, origin, "right", False, geometry)),
                ("window-management-denied", lambda: management_denied(p, origin))
            ]
            for name, run in cases:
                try:
                    run()
                    results[name] = "PASS"
                except Exception:
                    traceback.print_exc()
                    results[name] = "FAIL"
    finally:
        server.shutdown()
        server.server_close()
    print("RESULTS:", json.dumps(results), flush=True)
    print("GEOMETRY_RESULTS:", json.dumps(geometry), flush=True)
    if any(v != "PASS" for v in results.values()) or len(geometry) != 5 or any(v != "PASS" for v in geometry.values()):
        raise SystemExit(1)

if __name__ == "__main__":
    main()
