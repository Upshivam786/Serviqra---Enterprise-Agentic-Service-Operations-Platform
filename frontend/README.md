# Serviqra web app

For staff, in React, TypeScript and Vite. The [design](../docs/design/web-app.md) describes all screens. Built so far: signing in and out, the case list, and the case page with taking a case, changing the status, writing replies and internal notes, and AI drafts.

```bash
npm ci
npm run dev      # http://localhost:5173, passes /api and /health on to the API
npm run lint
npm run build
```

This is only for changing the app. To use it, start Docker as in the [README](../README.md#run-with-docker): the image builds the app, and the API serves it at <http://localhost:8000>. Node.js 22.22 or newer is needed only here.

Set `API_PROXY_TARGET` if the API is not on `http://127.0.0.1:8000`. For another port than 5173, set `WEB_PORT` here and `WEB_ORIGIN` for the API.

## Rules

- The app is never a security boundary: the API checks every permission.
- No password, token or text of a case goes into the browser's storage, an address or the console. Data is only in memory, and signing out clears it. The title of a tab holds the number of a case and never its subject, because browsers keep titles.
- Texts from people and the AI are shown as plain text, never as HTML, and links in them cannot be clicked.
- `app/web.py` sends the security headers with every file, and `Strict-Transport-Security` if `WEB_ORIGIN` is HTTPS. `npm run dev` cannot send them. A new address in `App.tsx` also needs a line in `app/web.py`, and a test fails without it.
- Every reply and note is sent with an `Idempotency-Key`. Trying the same text again uses the same key, so it is saved once (D93).
- Nothing of an AI draft is sent or set without a person pressing the button for it. A changed reply needs a new preview and a new confirmation, and the app never ticks the box itself.
- No library without a decision (D87), and exact versions only.

## Types of the API

`src/api/schema.d.ts` is made from the API and never edited. After a change of the API, with the API running:

```bash
npm ci --ignore-scripts --prefix api-types
npm run api-types
```

CI fails if the file does not match. The tool has a folder of its own because it needs an older TypeScript.

## Test

```bash
npx playwright install chromium
npm test         # units, in a real browser, with a made-up API
```

The browser tests open the app as Docker serves it. They need the whole stack, running with `EMBEDDING_PROVIDER=fake` and `CHAT_PROVIDER=fake`, and an empty database that is thrown away afterwards. **They fill it with sample accounts, so never use a database with real data.**

```bash
export E2E_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
docker compose exec -T -e E2E_PASSWORD api python - < e2e/sample_data.py
npm run test:browser   # Chromium. For another one: npx playwright install firefox, then BROWSER=firefox
```

Each run needs fresh data. `WEB_URL` is the address of the app, by default `http://localhost:8000`. `BROWSER=webkit` tests the engine of Safari, which takes the cookie of the session only over HTTPS; `.github/workflows/ci.yml` shows how. CI runs all three. Every accessibility check looks at the page as it is, at 200% zoom, and 320 pixels wide in the other colours.

What no program can check is in the [test by hand](../docs/testing/web-app-by-hand.md).
