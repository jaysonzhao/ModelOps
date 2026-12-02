"""Check the rendered ModelOps wizard at desktop, tablet and phone widths."""
import argparse
import os
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def check(checkout, chromium, temp):
    os.environ["DB_PATH"] = str(temp / "intake.db")
    sys.path.insert(0, str(checkout / "model_onboarding_pipeline/model-intake-ui"))
    from app import create_app
    app = create_app().test_client()

    def route(req):
        response = app.get(urlsplit(req.request.url).path)
        req.fulfill(status=response.status_code, content_type=response.content_type, body=response.get_data())

    # Measure the painted first letter, including labels that wrap onto a second line.
    metrics = """el => {
      const box = el.getBoundingClientRect(), label = el.closest('label');
      const walker = document.createTreeWalker(label, NodeFilter.SHOW_TEXT);
      let node = walker.nextNode();
      while (node && !node.textContent.trim()) node = walker.nextNode();
      const range = document.createRange(), start = node.textContent.search(/\\S/);
      range.setStart(node, start); range.setEnd(node, start + 1);
      const text = range.getBoundingClientRect();
      const hint = label.querySelector('.form-hint');
      return {width: box.width, gap: text.left - box.right, x: box.x, y: box.y,
              centers: Math.abs(text.y + text.height / 2 - box.y - box.height / 2),
              indent: hint ? Math.abs(hint.getBoundingClientRect().x - text.x) : 0};
    }"""
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chromium, args=["--disable-dev-shm-usage", "--no-zygote"])
        for width in (1440, 1024, 768, 390, 320):
            page = browser.new_page(viewport={"width": width, "height": 900})
            page.route("**/*", route)
            page.goto("http://intake.test/intake/")

            def fits():
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"Overflow at {width}px"

            fits()
            page.locator('[name="model-id"]').fill("example/" + "a" * 180)
            page.get_by_role("button", name="Next").click()
            fits()
            left = page.locator('[name="target-throughput"]').bounding_box()
            right = page.locator('[name="gpu-isolation-policy"]').bounding_box()
            if width >= 1024:
                assert right["x"] > left["x"] and abs(left["y"] - right["y"]) <= 1
            else:
                assert abs(left["x"] - right["x"]) <= 1 and right["y"] > left["y"]
            page.get_by_role("button", name="Next").click()
            master = page.locator('[name="run-garak-owasp"]')
            assert not master.is_checked()
            master.focus()
            page.keyboard.press("Space")
            assert master.is_checked()
            choices = page.locator('[name="garak-owasp-profiles"]')
            options = [item.evaluate(metrics) for item in choices.all()]
            assert len(options) in (4, 10)
            for item in [master.evaluate(metrics), *options, page.locator('[name="deploy-maas"]').evaluate(metrics)]:
                assert 12 <= item["width"] <= 20 and 3 <= item["gap"] <= 12
                assert item["centers"] <= 2 and item["indent"] <= 1
            if width >= 1024:
                assert options[0]["x"] < options[1]["x"] and abs(options[0]["y"] - options[1]["y"]) <= 1
            else:
                assert options[0]["x"] == options[1]["x"] and options[0]["y"] < options[1]["y"]
            if len(options) == 10:
                page.get_by_role("button", name="Select all 10").click()
                assert page.locator('[name="garak-owasp-profiles"]:checked').count() == 10
                page.get_by_role("button", name="Clear selection").click()
                choices.nth(2).check()
            fits()
            page.get_by_role("button", name="Next").click()
            page.get_by_role("checkbox", name="Show expert overrides").check()
            fits()
            if len(options) == 10:
                assert "LLM03:2025" in page.locator("#review-owasp-profiles").inner_text()
            print(f"{width}px: all four steps fit, controls align, {len(options)} options")
            page.close()
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--chromium", help="Use an existing Chromium executable.")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        check(args.checkout.resolve(), args.chromium, Path(temp))
