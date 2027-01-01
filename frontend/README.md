# Frontend

<!-- f11:aside meta -->
This folder holds a React, TypeScript and Vite app, a browser interface to the API server.
<!-- /f11:aside -->

<!-- f11:aside limits -->
The app sends no bearer token, and the API server requires one (`TANISHI_API_TOKEN`) on every route, so the app cannot talk to the server for now; use the CLI instead.
No entry in build/FEATURES.json checks this app.
<!-- /f11:aside -->

## Work on it

<!-- f11:aside howto -->
From this folder:

```bash
npm install
npm run dev
npm test
npm run lint
npm run build
```

The app finds the API at the origin in a `<meta name="tanishi-api-origin">` tag, then `VITE_API_BASE`, then the page's own origin.
<!-- /f11:aside -->
