"""Check that a busy Processes panel can be read on a phone."""
from pathlib import Path
import re
import subprocess
import tempfile

from test_overview_metric_wrap import browser_binary


ROOT = Path(__file__).resolve().parents[2]
PHONE_SIZES = ((390, 844), (430, 932), (844, 390), (932, 430))


def fixture() -> str:
    styles = "".join(
        f'<link rel="stylesheet" href="{(ROOT / "static/css" / name).as_uri()}">'
        for name in ("tokens.css", "layout.css", "components.css")
    )
    rows = "".join(
        '<div class="process-item"><span class="process-name">'
        f'Synthetic process {index}</span></div>'
        for index in range(1, 37)
    )
    return f"""<!doctype html>
<meta name="viewport" content="width=device-width, initial-scale=1">
{styles}
<div class="studio">
    <aside class="sidebar"></aside>
    <main class="main">
        <section class="processes-section">
            <header class="processes-header">Processes</header>
            <div class="processes-content" style="transition: none">
                <div class="processes-inner">{rows}</div>
            </div>
        </section>
    </main>
</div>
<script>
const panel = document.querySelector('.processes-content');
const sidebar = document.querySelector('.sidebar');
const lastRow = panel.querySelector('.process-item:last-child');
const failures = [];
const [width, height] = location.hash.slice(1).split('x').map(Number);
if (innerWidth !== width || innerHeight !== height) failures.push('unexpected viewport');
if (panel.clientHeight !== 0) failures.push('panel does not collapse');
panel.classList.add('expanded');
if (document.documentElement.scrollWidth > innerWidth) failures.push('page overflows');
if (lastRow.getBoundingClientRect().bottom > panel.getBoundingClientRect().bottom) {{
    failures.push('last process is clipped inside the panel');
}}
const main = document.querySelector('main');
main.scrollTo({{top: main.scrollHeight, behavior: 'instant'}});
if (lastRow.getBoundingClientRect().bottom > sidebar.getBoundingClientRect().top) {{
    failures.push('last process is covered by the phone bar');
}}
const result = document.createElement('output');
result.id = 'process-panel-result';
result.textContent = failures.length ? failures.join(', ') : 'PASS';
document.body.append(result);
</script>
"""


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="gpu-hot-process-panel-") as temporary:
        source = Path(temporary) / "processes.html"
        source.write_text(fixture(), encoding="utf-8")
        for width, height in PHONE_SIZES:
            browser = subprocess.run(
                [
                    browser_binary(), "--headless=new", "--disable-gpu", "--no-first-run",
                    "--disable-background-networking", "--force-device-scale-factor=1",
                    f"--window-size={width},{height}", "--dump-dom", f"{source.as_uri()}#{width}x{height}",
                ],
                capture_output=True, text=True, timeout=30, check=True,
            )
            match = re.search(r'<output id="process-panel-result">([^<]*)</output>', browser.stdout)
            verdict = match.group(1) if match else "no browser verdict"
            if verdict != "PASS":
                raise AssertionError(f"{width}x{height}: {verdict}")
            print(f"{width}x{height}: PASS")


if __name__ == "__main__":
    main()
