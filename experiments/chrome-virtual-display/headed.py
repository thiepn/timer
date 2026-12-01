"""Headed Chrome on disposable Xorg dummy outputs, not CDP-emulated screens."""
import json
import subprocess
import traceback
import tempfile
import time
from pathlib import Path
from threading import Thread
from http.server import ThreadingHTTPServer
from playwright.sync_api import sync_playwright, expect
import probe as fixture

# Use independently reported OS screen identities rather than synthetic CDP labels.
fixture.CONTROL = fixture.CONTROL.replace("s.label==='Synthetic external'", "!s.isPrimary")
fixture.AUDIENCE = fixture.AUDIENCE.replace("s.label==='Synthetic external'", "!s.isPrimary")
fixture.AUDIENCE = fixture.AUDIENCE.replace('<title>Synthetic audience</title>',
    '<title>Synthetic audience</title><style>html,body{width:100%;height:100%;margin:0}html:fullscreen{width:100%;height:100%;background:#123456}</style>')

def randr(*args):
    subprocess.run(["xrandr", *args], check=True)

def layout(side, mode):
    if side == "off":
        randr("--output","DUMMY1","--off","--output","DUMMY0","--primary","--mode","probe800","--pos","0x0")
    elif side == "right":
        randr("--output","DUMMY0","--primary","--mode","probe800","--pos","0x0","--output","DUMMY1","--mode",mode,"--right-of","DUMMY0")
    else:
        randr("--output","DUMMY1","--mode",mode,"--pos","0x0","--output","DUMMY0","--primary","--mode","probe800","--right-of","DUMMY1")
    randr("--listactivemonitors")

SCREEN_DETAILS = """async()=>{const d=await getScreenDetails();return {current:d.currentScreen.left,screens:d.screens.map(s=>({left:s.left,top:s.top,width:s.width,height:s.height,primary:s.isPrimary,label:s.label}))}}"""

def geometry(audience, context, target):
    cdp = context.new_cdp_session(audience)
    samples = []
    for _ in range(10):
        data = audience.evaluate("""()=>({full:document.fullscreenElement===document.documentElement,
            innerWidth,innerHeight,outerWidth,outerHeight,screenX,screenY,
            viewportWidth:visualViewport.width,viewportHeight:visualViewport.height,
            elementWidth:document.documentElement.getBoundingClientRect().width,
            elementHeight:document.documentElement.getBoundingClientRect().height,
            devicePixelRatio})""")
        data["bounds"] = cdp.send("Browser.getWindowForTarget")["bounds"]
        samples.append(data)
        width, height = target["width"], target["height"]
        size = all(abs(data[k]-v)<=2 for k,v in [
            ("innerWidth",width),("innerHeight",height),
            ("viewportWidth",width),("viewportHeight",height),
            ("elementWidth",width),("elementHeight",height)])
        bounds = data["bounds"]
        native = (bounds["windowState"]=="fullscreen" and
            abs(bounds["width"]-width)<=2 and abs(bounds["height"]-height)<=2 and
            abs(bounds["left"]-target["left"])<=2 and abs(bounds["top"]-target["top"])<=2)
        if data["full"] and size and native:
            print("HEADED GEOMETRY PASS:",json.dumps(data),flush=True)
            return
        audience.wait_for_timeout(500)
    print("HEADED GEOMETRY FAIL:",json.dumps(samples),flush=True)
    raise AssertionError("Fullscreen state, viewport and native bounds must all match the selected display")

def run(p, origin, side, mode, automatic):
    layout("off",mode)
    if side=="left":
        layout("left",mode)
    primary_x = 1920 if side=="left" else 0
    profile=tempfile.TemporaryDirectory(prefix="synthetic-chrome-")
    process=subprocess.Popen(["google-chrome","--no-first-run","--no-default-browser-check",
        "--remote-debugging-address=127.0.0.1","--remote-debugging-port=0",
        "--user-data-dir="+profile.name,"--ozone-platform=x11","--force-device-scale-factor=1",
        f"--window-position={primary_x},0","--window-size=760,540","about:blank"],
        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    browser=None
    try:
        portfile=Path(profile.name)/"DevToolsActivePort"
        deadline=time.monotonic()+20
        while not portfile.exists() and time.monotonic()<deadline and process.poll() is None:
            time.sleep(.1)
        if not portfile.exists():
            raise RuntimeError("Ordinary Chrome did not expose its local test debugging endpoint")
        port=portfile.read_text().splitlines()[0]
        # no_defaults leaves real OS focus and native window size intact.
        # New Playwright contexts would re-enable the unwanted emulation.
        browser=p.chromium.connect_over_cdp("http://127.0.0.1:"+port,no_defaults=True)
        context=browser.contexts[0]
        control=context.pages[0]
        root=browser.new_browser_cdp_session()
        print("HEADED CHROME:",json.dumps(root.send("Browser.getVersion")),flush=True)
        root.send("Browser.setPermission",{"permission":{"name":"window-management"},"origin":origin,"setting":"granted"})
        root.send("Browser.setPermission",{"permission":{"name":"fullscreen","allowWithoutGesture":True},"origin":origin,"setting":"granted" if automatic else "denied"})
        control.goto(origin)
        cdp=context.new_cdp_session(control)
        window=cdp.send("Browser.getWindowForTarget")
        # Set the OPERATOR's initial desktop position, never change the audience
        # through CDP. Fullscreen must result solely from the page API.
        cdp.send("Browser.setWindowBounds",{"windowId":window["windowId"],
            "bounds":{"left":primary_x+10,"top":10,"width":760,"height":540}})
        if side=="right":
            expect(control.locator("#status")).to_have_text("no external display")
            layout("right",mode)
        expect(control.locator("#status")).to_have_text("ready",timeout=12000)
        control.wait_for_timeout(500)
        info=control.evaluate(SCREEN_DETAILS)
        print("OS SCREENS:",json.dumps(info),flush=True)
        fixture.check(len(info["screens"])==2,"two distinct OS-level outputs exposed to Chrome")
        target=next(s for s in info["screens"] if not s["primary"])
        primary=next(s for s in info["screens"] if s["primary"])
        fixture.check(info["current"]==primary["left"],"operator on primary screen")
        fixture.check((target["left"]>primary["left"])==(side=="right"),"requested left/right layout")
        def launch(expected):
            with context.expect_page(timeout=10000) as opened:
                control.locator("#launch").click()
            audience=opened.value
            expect(control.locator("#status")).to_have_text(expected,timeout=25000)
            report=control.evaluate("probe.report")
            print("HEADED REPORT:",json.dumps(report),flush=True)
            fixture.check(report["activation"] is False and report["clicks"]==0,"no audience gesture or transient activation")
            fixture.check(len(context.pages)==2,"exactly two independent windows")
            return audience,report
        audience,report=launch("fullscreen" if automatic else "fullscreen rejected")
        if not automatic:
            fixture.check(not audience.evaluate("Boolean(document.fullscreenElement)"),"denied auto fullscreen remains windowed")
            audience.locator("#manual").click()
            expect(control.locator("#status")).to_have_text("fullscreen")
            report=control.evaluate("probe.report")
            fixture.check(report["clicks"]==1,"explicit manual fallback")
        fixture.check(report["full"] and report["screen"]==target["left"],"fullscreen API on correct OS screen")
        geometry(audience,context,target)
        control.locator("#increment").click()
        expect(audience.locator("#count")).to_have_text("1")
        fixture.check(not control.evaluate("Boolean(document.fullscreenElement)"),"operator remains windowed")
        fixture.check(control.evaluate(SCREEN_DETAILS)["current"]==primary["left"],"operator remains on primary display")
        geometry(audience,context,target)
        if automatic and side=="right":
            layout("off",mode)
            expect(control.locator("#status")).to_have_text("no external display",timeout=12000)
            if not audience.is_closed():
                audience.wait_for_event("close",timeout=10000)
            layout("right",mode)
            expect(control.locator("#status")).to_have_text("ready",timeout=12000)
            audience,report=launch("fullscreen")
            geometry(audience,context,target)
            expect(audience.locator("#count")).to_have_text("1")
            fixture.check(control.evaluate("probe.launches")==2,"reconnect relaunch without duplicate audience")
    finally:
        if browser:
            browser.close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        profile.cleanup()
        layout("off",mode)

def main():
    server=ThreadingHTTPServer(("127.0.0.1",0),fixture.Handler)
    Thread(target=server.serve_forever,daemon=True).start()
    origin="http://127.0.0.1:"+str(server.server_port)
    results={}
    try:
        with sync_playwright() as p:
            for side,mode,automatic in [("right","probe720",True),("left","probe1080",True),("right","probe720",False)]:
                label=f"{side}-{mode}-{'automatic' if automatic else 'manual'}"
                try:
                    run(p,origin,side,mode,automatic)
                    results[label]="PASS"
                except Exception:
                    traceback.print_exc()
                    results[label]="FAIL"
    finally:
        server.shutdown()
        server.server_close()
    print("HEADED_RESULTS:",json.dumps(results),flush=True)
    if any(v!="PASS" for v in results.values()):
        raise SystemExit(1)

if __name__=="__main__":
    main()
