"""Browser regression for iOS patient upload selection (synthetic files only)."""
from pathlib import Path
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
HTML = """<form class="patient-upload-studio" method="post" enctype="multipart/form-data" action="/upload" data-max-file-mb="10">
<input type="file" name="file" data-patient-file multiple><input name="note" value="QA only">
<input name="csrfmiddlewaretoken" value="synthetic-csrf"><input name="shared_with_customer" value="on">
<ul data-upload-list></ul><span data-upload-count></span><span data-upload-error></span>
<button type="submit" data-upload-submit>Save</button></form>"""

def run(browser, ios):
    received = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(HTML.encode())
        def do_POST(self):
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    page = browser.new_page()
    page.goto(f"http://127.0.0.1:{server.server_port}/")
    page.evaluate("""ios => { window.Capacitor = {getPlatform: () => ios ? 'ios' : 'android'}; if(ios) {window.DataTransfer = function(){throw Error('Unexpected DataTransfer')}; URL.createObjectURL = () => {throw Error('Unexpected full image decode')};} }""", ios)
    page.add_script_tag(path=str(ROOT / "static/booking/patient-upload-studio-v1.js"))
    inp = page.locator("input[type=file]")
    inp.set_input_files({"name":"first.jpg","mimeType":"image/jpeg","buffer":b"synthetic-first"})
    inp.set_input_files({"name":"second.heic","mimeType":"image/heic","buffer":b"synthetic-second"})
    assert page.locator(".patient-upload-item").count() == 2
    assert page.locator(".patient-upload-thumb img").count() == (0 if ios else 2)
    if ios:
        assert page.locator("form").get_attribute("data-ios-upload-formdata") == "1"
        page.locator(".patient-upload-remove").first.click()
        accepted = page.evaluate("""() => {const detail={file:new File(['synthetic-camera'],'camera.jpg',{type:'image/jpeg'}),accepted:false};document.querySelector('input[type=file]').dispatchEvent(new CustomEvent('patient-upload-native-file',{detail})); return detail.accepted;}""")
        assert accepted
        inp.set_input_files({"name":"bad.exe","mimeType":"application/octet-stream","buffer":b"invalid"})
        assert page.locator("[data-upload-error]").is_visible()
        assert page.locator(".patient-upload-item").count() == 2
    with page.expect_navigation():
        page.locator("button[type=submit]").click()
    assert len(received) == 1
    data = received[0]
    for value in (b"second.heic", b"synthetic-second", b"synthetic-csrf", b"QA only", b"shared_with_customer"):
        assert value in data
    if ios:
        assert b"first.jpg" not in data and b"bad.exe" not in data
        assert b"camera.jpg" in data and b"synthetic-camera" in data
    else:
        assert b"first.jpg" in data and b"synthetic-first" in data
    page.close()
    server.shutdown()
    server.server_close()

if __name__ == "__main__":
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH') or None, args=["--no-sandbox"])
        run(browser, True)
        run(browser, False)
        browser.close()
    print("PASS: synthetic iOS and Android selection, removal, camera event and multipart submission")
