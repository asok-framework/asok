# Changelog

## 0.8.3 (2026-12-24)

Many settings were ignored, without any message, when they were written in `.env`. They now work there.

### Before you upgrade

**Read your `.env` again:** lines that had no effect until now are applied after the upgrade. Check these first:

- **`ALLOWED_HOSTS`** must contain every domain of your site, such as `example.com,www.example.com`. A missing one makes forms fail on that domain. The value `localhost,127.0.0.1`, which `asok build` used to write, is ignored in production with a warning: replace it with your domain.
- **`RATE_LIMIT`** and **`RATE_LIMIT_PER_MINUTE`**
- **`GRAPHQL_ENABLED`** and the other `GRAPHQL_*` settings
- **`CSP_UNSAFE_EVAL=true`** now really allows `eval()` in the browser. Remove it if you do not need it.

Settings made in `wsgi.py` still win over `.env`.

### Added

- **The interactive API docs can now test authenticated routes.** In DEBUG only, a Bearer token may be passed to the `/docs` "Try it out" sandbox as an `access_token` query parameter (GET) or JSON body field (POST/PUT/PATCH); Asok promotes it to the `Authorization` header internally so `request.user` resolves. Previously the docs UI could not reach `request.user`-protected endpoints because it cannot set custom request headers. Ignored in production (a token in a query string must never be honored there).
- **Bearer tokens now carry a random `jti`** so two tokens issued for the same user in the same second are no longer byte-identical. This lets applications implement precise per-token revocation (e.g. a logout blacklist) without one token's revocation affecting another. Backward compatible: tokens issued before 0.8.3 still verify. Uses only the standard library.

### Fixed

- **Settings in `.env`:** these are now read: `ALLOWED_HOSTS`, `ALLOW_WEBSOCKET_NO_ORIGIN`, `API_DESCRIPTION`, `API_LOGO`, `API_TITLE`, `APP_URL`, `CSP_REPORT_URI`, `CSP_STRICT_STYLES`, `DATABASE_BACKUP_ENABLED`, `DOCS_PATH`, `GRAPHQL_ENABLED`, `GRAPHQL_MAX_COMPLEXITY`, `GRAPHQL_MAX_DEPTH`, `GRAPHQL_PATH`, `GRAPHQL_PLAYGROUND`, `MAGIC_LINK_TTL`, `OPENAPI_PATH`, `PROJECT_NAME`, `RATE_LIMIT`, `RATE_LIMIT_PER_MINUTE`, `SITE_LOGO`, `STRICT_CSRF_PORT` and `VERSION`.
- **`HTML_MINIFY=false`** and **`GRAPHQL_DISABLE_INTROSPECTION=false`** in `.env` did the opposite of what they say.
- **Typing errors:** a value that is neither true nor false, such as `CSRF=ture` or an empty one, is ignored with a warning. It used to mean "false", and could turn a protection off.
- **`CSP_UNSAFE_EVAL`** had no effect.
- **`asok build`** no longer writes `ALLOWED_HOSTS=localhost,127.0.0.1` in `.env.production`.
- **`OPENAPI_AUTHORIZE` / `DOCS_AUTHORIZE` set to a non-callable** (e.g. `False`) no longer crashes `/docs` with `TypeError: 'bool' object is not callable`. Only a callable is treated as an authorization hook; any other value (including `False`) means "no restriction".
- **Accessibility of the built-in `/docs` and admin pages:** the `/docs` version label now meets WCAG AA contrast (was rendered at `opacity: 0.5`), operation sub-headings use `h3` so the outline no longer skips a level after the `h2` section titles, and the admin profile's password-help sentence no longer inherits the wide letter-spacing meant for its uppercase section label.

## 0.8.2 (2026-12-19)

Security and bug-fix release. **Upgrading is recommended for every production site**, most of all if your templates use macros (`{% macro %}`), imported ones included: see the first item under *Security*.

It is a patch release, but closing some of these holes changes existing behaviour. Read *Before you upgrade* first.

### Before you upgrade

Back up your database, and try the new version on a copy of your site.

**Deployment**

- **`/metrics` is closed in production.** Outside `DEBUG` it answers 404 until you set `METRICS_TOKEN` (your scraper then sends `Authorization: Bearer <token>`) or `METRICS_PUBLIC=True`. The route labels are now route patterns, no longer the visited addresses: check your dashboards.
- **Regenerate your nginx and systemd files.** The old nginx file let clients forge their IP address and could serve the source of templates under `/static/html/`. If you edited it by hand, apply the same changes yourself.
- **Client IP behind proxies.** With an explicit `TRUSTED_PROXIES` list, Asok now uses the last address that is not one of your proxies. Make sure the list is complete. With `"*"`, your proxy must overwrite `X-Forwarded-For`, as the new nginx file does.
- **Quotes in `.env`.** The CLI and the development server now remove the quotes around values, as the production server already did. If your `SECRET_KEY` is quoted, its value changes there: local sessions and tokens signed with it stop working.
- **`asok build --output`** only accepts a folder inside the project that is empty or comes from a previous build.
- **Backups** now fail when a table could not be saved or restored, or when the requested snapshot does not exist. Scripts that ignored the problem will stop.

**Accounts and admin**

- **Multi-tenant apps: users must sign in again.** Sessions and bearer tokens are now tied to one tenant, and those issued before the upgrade are refused inside a tenant. Set `TENANT_SHARED_SESSIONS=True` only if all tenants share the same users table.
- **Delegated admins have limits.** Someone who is not a super-admin can no longer edit or delete an account that has more rights than they do, nor grant a role that exceeds their own rights.
- **Super-admins only:** the jobs pages and the permanent bulk delete.
- **Changing your e-mail in `/me`** requires the current password.
- **Cloning a record** is a POST request: an old link to the clone address no longer works.
- **Login attempts** are counted per IP address, whatever the browser. People behind the same address share the limit.

**Code**

- **Global scopes apply everywhere.** `find()`, `all()`, `count()`, `exists()` and `search()` now follow a model's own global scopes, as `query()` did. Code that relied on them to see hidden rows must change.
- **`or_where()`** conditions are grouped before global scopes are added, so they can no longer bring back soft-deleted rows.
- **`Model.create(id=...)`** ignores `id`, unless you pass `_trust=True`.
- **Static pages (`SSG`, `REVALIDATE`, `get_static_paths`)** run your app's own middlewares on every visit, and are then sent with `Cache-Control: private, no-cache`. They are generated *without* middleware, so a page must not expect a value set by one. Plain templates without a controller are rendered on each request in such apps. Nothing changes for apps without a middleware of their own.
- **GraphQL** only accepts POST requests with a JSON content type, and answers 415 otherwise.
- **Redis jobs:** failed jobs stored before the upgrade have no signature and cannot be retried. Retry or clear them first.

### Security

- **Templates:** in production, a macro kept the context of the first visitor who displayed it. Other visitors could receive that person's CSRF token, language or user data. Macros now always use the current visitor's context.
- **Tenants:** a session or token opened in one tenant was accepted in another. Cached pages are now separated by tenant too.
- **Admin:** closed several ways for a delegate to raise their own rights or take over an account. Row scopes and locked fields also apply to CSV import, filters, charts and search. Secrets are never exported, sorted on, cloned or written to the audit log.
- **Two-factor sign-in:** knowing the password no longer lets someone reset the counter of failed codes.
- **GraphQL:** internal attributes, methods and protected fields can no longer be read or used as filters. In production, internal errors are hidden.
- **WebSocket:** a connection stops working once its session is logged out or revoked, and no longer overwrites newer session data.
- **Uploads:** files are checked again with the strictest list, never overwrite each other, and are served with `nosniff`.
- **Denial of service:** the HTML sanitizer and the Markdown filter run in linear time. Under ASGI, an oversized body is refused before it is read in full.
- **Rate limiting:** simultaneous first requests are all counted, and 429 answers carry `Retry-After` and the security headers.
- **Redirects:** `redirect()` imported from `asok` now refuses addresses such as `/\evil.example`, which browsers open on another site. `request.redirect()` already did.
- **Command-line downloads:** Tailwind, esbuild, libwebp and the GraphiQL files are checked against a pinned SHA-256 before being installed.
- **Secrets on disk and in logs:** `.env.production` and the systemd files are readable by their owner only, and slow-query logs leave out the parameters in production.

### Fixed

- **ASGI:** `request.redirect()` and `request.abort()` answered 500 as soon as a middleware was active, including the built-in rate limiter.
- **SSG / ISR:** a page that fails during the build is no longer saved as a static page, and background refreshes keep the right tenant.
- **Content-Security-Policy:** the WebSocket address uses the site's real domain behind a proxy.
- **Development server:** extensions that were already loaded when `asok dev` started kept the old Asok classes, and their HTML, such as icons, was displayed as text.
- **Development server:** `asok dev --port` accepts ports above 8100.
- **Admin trash:** a restored record gets its former id back, so the records that refer to it still find it.
- **Admin clone:** records with a unique text or slug could never be cloned. The copy now gets its own value, such as `my-post-copy`.
- **Content-Security-Policy:** pages served over HTTPS no longer list `ws://` addresses nor the WebSocket port, which browsers cannot use there.
- **Framing:** with `X-Frame-Options` set to `SAMEORIGIN` in `SECURITY_HEADERS`, `frame-ancestors` is now `'self'`. It stayed at `'none'`, which cancelled the setting. A `frame-ancestors` set in `CSP` still wins.
- **Generated nginx file:** it no longer repeats, with another value, the security headers that Asok already sends.
- **Active sessions:** the page shows the name of each user again, instead of `User #1`.
- **IP location:** the `.asok/geo.csv` file takes about fifteen times less memory in each worker, and the active sessions page shows the name of the country instead of its code.
- **Background jobs page:** it says when Redis does not answer, or when the app has no queue, instead of showing zeros and "all workers are healthy".
- **Generated systemd files:** the worker waits for Redis on systems where the service is named `redis`, not only `redis-server`.
- **Multilingual pages** tell caches that they vary with the language.
- **Backups:** fixed restoring to PostgreSQL and MySQL/MariaDB, including many-to-many tables, booleans and the next automatic id.
- **Migrations:** altering a SQLite column keeps its unique constraints and indexes. A broken migration file stops the generation of new ones instead of being skipped.
- **Generators:** names such as `blog-post` give valid Python classes.
- **Search:** `%` and `_` typed by a user are matched literally on every database.
- **Tables:** pagination keeps the active search and filters.
- **Optimized images:** for `photo.png`, only `photo.png.webp` is served, never a different picture named `photo.webp`. File fields fall back to the original when the optimized copy does not exist, instead of showing a broken image. A missing `cwebp` is now logged: it is not part of the build, so run `asok image --install` on the server too.
- **Image addresses written by hand:** `asok build` keeps only `logo.png.webp`, so `/images/logo.png` answered 404 in production. It now returns the optimized copy.
- **Media library:** deleting an image also deletes its optimized copy, which used to stay online.
- **Optimized copies** keep the permissions of the original, are never overwritten by a later upload of the same name, and are refreshed by `asok image --optimize` when the image has changed.
- **`asok assets --install`** no longer overwrites an esbuild installed on the system.

### Improved

- **Accessibility:** modals keep the keyboard focus and give it back when closed, tabs work with the arrow keys, and animations respect the "reduce motion" setting.

### New settings

| Setting | Default | Purpose |
|---|---|---|
| `METRICS_TOKEN` | `None` | Token required to read `/metrics` |
| `METRICS_PUBLIC` | `False` | Opens `/metrics` to everyone in production |
| `TENANT_SHARED_SESSIONS` | `False` | Accepts one session in every tenant |

**Full changelog**: https://github.com/asok-framework/asok/compare/v0.8.1...v0.8.2
