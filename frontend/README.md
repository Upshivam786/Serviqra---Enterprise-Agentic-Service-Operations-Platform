# Serviqra frontend

React, TypeScript and Vite skeleton. Business screens arrive in later phases.

```bash
npm ci
npm run dev      # http://localhost:5173, proxies /api and /health to the API
npm run lint
npm run build
```

Set `API_PROXY_TARGET` if the API is not on `http://127.0.0.1:8000`.

The frontend is never a security boundary: the API checks every permission.
