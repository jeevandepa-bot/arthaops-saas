// Service Worker: persistently caches OCRia-nano / Tesseract / WASM model weights
// across page reloads and app deployments without caching app HTML/JS/API routes.
const MODEL_CACHE = 'arthaops-ocr-models-v1';

function isModelAsset(url) {
  return (
    url.includes('huggingface.co') ||
    url.includes('hf.co') ||
    url.includes('xethub') ||
    url.includes('liteparse-wasm') ||
    url.includes('tesseract') ||
    url.includes('pdfjs-dist') ||
    url.endsWith('.onnx') ||
    url.endsWith('.wasm') ||
    url.endsWith('.traineddata.gz')
  );
}

self.addEventListener('install', (event) => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET' || !isModelAsset(req.url)) return;

  event.respondWith(
    caches.open(MODEL_CACHE).then(async (cache) => {
      const cached = await cache.match(req);
      if (cached) return cached;
      const res = await fetch(req);
      if (res && res.ok && res.type !== 'opaque') {
        cache.put(req, res.clone()).catch(() => {});
      }
      return res;
    })
  );
});
