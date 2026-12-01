"""A tiny stand-in for Fandango's seat map + ticket-type pages, for offline tests.

It mimics what the real pages expose to the scraper:
  * jump URL -> 302 -> /seatselection?...&route=map-seat-map
  * the first `fail` loads of a showtime show "not found. Please try again."
  * seat checkboxes named "Seat: A13 - This seat is available."
  * "There are X out of Y seats available for this showtime."
  * a privacy banner covering the bottom NEXT button
  * after NEXT: route=map-ticket-types with "Adult $21.77 / $18.82 + $2.95 Fee*" lines
  * the ticket page fires a POST to /MobileExpress/ConfirmOrder, which the scraper must block
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>Seats</title>
<style>
 .sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
 .seat input{opacity:0;position:absolute} .seat{display:inline-block;width:22px;height:22px;margin:2px;border:1px solid #999;position:relative}
 #bar{position:fixed;bottom:0;left:0;right:0;height:60px;background:#f60}
 #banner{position:fixed;bottom:0;left:0;right:0;height:90px;background:#222;color:#fff;z-index:10}
 #modal{position:fixed;top:30%;left:30%;background:#fff;border:2px solid red;padding:20px}
</style></head><body>
<div id="app">Loading</div>
<div id="banner">This site is now part of Versant. Your Privacy Choices <button>Continue</button></div>
<script>
const q = new URLSearchParams(location.search);
const id = q.get('row_count'), fail = parseInt(q.get('fail')||'0'), matinee = q.get('matinee')==='1';
const k = 'loads_'+id; const n = parseInt(sessionStorage.getItem(k)||'0')+1; sessionStorage.setItem(k, n);
const app = document.getElementById('app');
function seatMap(){
  const rows = ['A','B','C'], taken = new Set(['A1','A2','B5']); let html = '<h1>Mock Movie 3D</h1>';
  let avail = 0, total = 0;
  for (const r of rows){ html += '<div>'; for (let i=1;i<=20;i++){ const s=r+i; total++;
    let st = taken.has(s) ? 'This seat is unavailable.' : 'This seat is available.';
    if (s==='A3') st = 'Wheelchair accessible seat. This seat is available.';
    if (!taken.has(s)) avail++;
    html += `<label class="seat"><input type="checkbox" aria-label="Seat: ${s} - ${st}" ${taken.has(s)?'disabled':''}></label>`; }
    html += '</div>'; }
  html += `<p class="sr">There are ${avail} out of ${total} seats available for this showtime.</p>`;
  html += '<div id="bar"><span id="count">0 Selected</span> <button id="go">SELECT UP TO 20 SEATS</button></div>';
  app.innerHTML = html;
  app.querySelectorAll('input[type=checkbox]').forEach(cb => cb.addEventListener('change', () => {
    const c = app.querySelectorAll('input:checked').length;
    document.getElementById('count').textContent = c + ' Selected';
    document.getElementById('go').textContent = c ? 'NEXT' : 'SELECT UP TO 20 SEATS';
  }));
  document.getElementById('go').addEventListener('click', () => {
    if (!app.querySelectorAll('input:checked').length) return;
    history.pushState({}, '', location.href.replace('route=map-seat-map','route=map-ticket-types'));
    setTimeout(ticketTypes, 300);
  });
}
function ticketTypes(){
  app.innerHTML = (matinee ? '<div>MATINEE DISCOUNT</div>' : '') +
   '<div><div>Adult $21.77</div><div>$18.82 + $2.95 Fee*</div></div>' +
   '<div><div>Senior $20.48</div><div>$17.53 + $2.95 Fee*</div></div>' +
   '<div><div>Child $19.18</div><div>$16.23 + $2.95 Fee*</div></div>' +
   '<button>NEXT</button>';
  fetch('/MobileExpress/ConfirmOrder', {method:'POST', body:'{}'}).then(()=>window.__post='sent').catch(()=>window.__post='blocked');
}
setTimeout(() => {
  if (n <= fail) { app.innerHTML = '<div id="modal">not found. Please try again. <button>OK</button></div>'; return; }
  seatMap();
}, 400);
</script></body></html>"""


class MockSite:
    def __init__(self):
        self.posts: list[str] = []
        site = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urlparse(self.path)
                if u.path == "/jump":
                    qs = parse_qs(u.query)
                    loc = (f"/seatselection?row_count={qs['id'][0]}&fail={qs.get('fail', ['0'])[0]}"
                           f"&matinee={qs.get('matinee', ['0'])[0]}&route=map-seat-map")
                    self.send_response(302)
                    self.send_header("Location", loc)
                    self.end_headers()
                    return
                body = PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                site.posts.append(self.path)
                self.send_response(200)
                self.end_headers()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def url(self, showtime_id: int, fail: int = 0, matinee: bool = False) -> str:
        return f"http://127.0.0.1:{self.port}/jump?id={showtime_id}&fail={fail}&matinee={int(matinee)}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
