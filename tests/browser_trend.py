"""Check the generated snapshot in an iframe without contacting external services."""
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright

url = (Path(__file__).resolve().parents[1]/'defect_dashboard_embed.html').as_uri()
with sync_playwright() as p:
    browser = p.chromium.launch()
    for width,height in [(1390,860),(390,667),(320,640)]:
        page = browser.new_page(viewport=dict(width=width,height=height),has_touch=width<900)
        errors, requests = [], []
        page.on('pageerror',lambda e: errors.append(str(e)))
        page.on('request',lambda r: requests.append(r.url))
        page.goto(url)
        page.wait_for_selector('.wt-day')
        requests.clear()
        for domain,scope in page.evaluate('DATA.domains').items():
            page.locator(f'[data-domain="{domain}"]').click()
            page.wait_for_timeout(100)
            t = scope['workTrend']
            assert page.locator('#summary strong').first.inner_text()==str(scope['summary']['total'])
            assert page.locator('.wt-kpis strong').first.inner_text()==str(t['new'])+'건'
            if t['closed'] is not None:
                assert page.locator('.wt-kpis strong').nth(1).inner_text()==str(t['closed'])+'건'
                assert page.locator('[data-series="closed"]').is_enabled()
                assert '최종 편집일' in page.locator('#workTrend').inner_text()
                assert page.locator('.wt-day i:nth-child(2) b').all_inner_texts()==[str(d['closed']) for d in t['days']]
            assert page.locator('.wt-kpis .card span').all_text_contents()==['신규 결함','종료 결함','신규 Critical','일평균 신규 결함']
            assert '순증감' not in page.locator('#workTrend').inner_text()
            assert page.locator('.wt-kpis strong').nth(2).inner_text()==str(t['critical'])+'건'
            assert page.locator('.wt-kpis strong').nth(3).inner_text()==f"{t['average']:.1f}건"
            tops=page.locator('.wt-kpis .card').evaluate_all('(cards)=>cards.map(c=>c.offsetTop)')
            assert len(set(tops))==(1 if width>=900 else 2)
            assert page.locator('#heatmap .tile').last.get_attribute('title').endswith(f"등록 {scope['heatmap'][-1]['new']}건")
            assert page.locator('#reportBoardScope').inner_text().startswith('전체' if domain=='ALL' else domain)
            assert page.locator('#funnel .funnel-row > div:first-child').all_text_contents()==['등록','진행중','QA확인','종료']
            assert page.locator('.wt-day').count()==5
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            if width>=900:
                assert page.evaluate('document.documentElement.scrollHeight<=innerHeight')
            today = datetime.now(ZoneInfo('Asia/Seoul')).date().isoformat()
            assert ('오늘 집계 중' in page.locator('#workTrend').inner_text())==(today==t['days'][-1]['date'])
            last = page.locator('.wt-day').last
            last.tap() if width<900 else last.hover()
            tip = last.locator('small')
            assert tip.is_visible() and t['days'][-1]['date'] in tip.inner_text()
            assert f"신규 결함 {t['days'][-1]['new']}건" in tip.inner_text()
            if t['closed'] is not None:
                assert f"종료 결함 {t['days'][-1]['closed']}건" in tip.inner_text()
            rect = tip.bounding_box()
            assert rect['x']>=0 and rect['x']+rect['width']<=width
            toggle=page.locator('[data-series="critical"]')
            n=page.locator('.wt-day i').count()
            toggle.click()
            assert page.locator('.wt-day i').count()==n-5
            toggle.click()
            assert page.locator('.wt-day i').count()==n
        assert not errors and not requests,(errors,requests)
        print('PASS',width,height)
        page.close()
    browser.close()
