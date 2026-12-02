// Give Chromium a loopback origin while keeping Docker on an internal network.
const assert = require('node:assert/strict');
const { isIPv4 } = require('node:net');
const http = require('node:http');

module.exports = function dockerProxy(address) {
  assert.ok(isIPv4(address), 'Pass the disposable Docker application IPv4 address');
  const [a, b] = address.split('.').map(Number);
  assert.ok(a === 10 || a === 127 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168),
    'The test must use a private Docker address');
  return http.createServer((req, res) => {
    if (req.headers.host !== '127.0.0.1:' + req.socket.localPort) {
      res.writeHead(400).end();
      return;
    }
    // Avoid reusing stale connections when switching between idle windows.
    const upstream = http.request({
      host: address, port: 8100, method: req.method, path: req.url,
      headers: { ...req.headers, connection: 'close' }, agent: false,
    }, response => {
      res.writeHead(response.statusCode, { ...response.headers, connection: 'close' });
      response.pipe(res);
    });
    upstream.on('error', () => res.destroy());
    res.on('close', () => upstream.destroy());
    req.pipe(upstream);
  });
};
