# Multi-Mode Rendering Example

This example demonstrates all rendering modes in a single `Shetab` application sharing async SQLite, compile-time DI, authentication middleware, and security headers:

| Route | Mode | Description |
|---|---|---|
| `/` | `render="python"` | Native Python HTML (`SafeHTML`, `html_format`) |
| `/about` | `render="template"` | Precompiled Jinja2 template with layout & include |
| `/blog/{slug}` | `render="ssg"` | Static Site Generation via `static_paths` |
| `/dashboard` | `render="react"` | React 19 SSR + React Router DOM + `<Image />` + Vite hydration |
| `/_shetab/image` | `ImageConfig` | On-demand Pillow WebP/AVIF resizing, caching, and LQIP blur |
| `/api/items` | `json` (default) | Typed JSON API backed by SQLAlchemy async |

## Run Locally

```bash
cd examples/multi_mode_app
npm install
uv run shetabpy check --scan app
uv run shetabpy build --scan app
uv run shetabpy start
```
