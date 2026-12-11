from playwright.sync_api import sync_playwright
import json

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True, executable_path=r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    page = browser.new_page(viewport={"width": 390, "height": 844})
    page.goto("http://127.0.0.1:8765/", wait_until="domcontentloaded", timeout=15000)
    page.wait_for_timeout(3000)

    script = """
    () => {
      const vp = window.innerHeight;
      const ids = ['pageHome','homeScroll','homeFridgeSimpleCard','homeDiarySimpleCard','homeSolarTipCard','homeInput','homeVideoCard'];
      const info = {};
      ids.forEach(id => {
        const el = document.getElementById(id);
        if (!el) { info[id] = {exists:false}; return; }
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        info[id] = {
          exists: true,
          top: Math.round(r.top),
          bottom: Math.round(r.bottom),
          h: Math.round(r.height),
          overflowY: cs.overflowY,
          display: cs.display
        };
      });
      // 滚动到底部
      window.scrollTo(0, document.documentElement.scrollHeight);
      const afterScroll = {};
      ids.forEach(id => {
        const el = document.getElementById(id);
        if (!el) return;
        const r = el.getBoundingClientRect();
        afterScroll[id] = { top: Math.round(r.top), bottom: Math.round(r.bottom) };
      });
      return {
        docScrollH: document.documentElement.scrollHeight,
        viewportH: vp,
        pageHome: info.pageHome,
        homeScroll: info.homeScroll,
        solar: info.homeSolarTipCard,
        input: info.homeInput,
        video: info.homeVideoCard,
        solarVisible: info.homeSolarTipCard.top >= 0 && info.homeSolarTipCard.bottom <= vp,
        videoOnPage: info.homeVideoCard.bottom <= info.pageHome.bottom,
        afterScroll
      };
    }
    """
    result = page.evaluate(script)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    page.screenshot(path=r"d:\jiayaoji\_local_v740d.png")
    print("SCREENSHOT_OK")
    browser.close()
