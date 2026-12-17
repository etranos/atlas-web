# Vendored third-party files (pinned)

Served from the site itself so the annotation page makes no third-party requests
(no CDN, no Google Fonts, no analytics). Update deliberately and re-run the tests.

| File | Source | Version | SHA-256 |
|---|---|---|---|
| `supabase-js-2.120.0.umd.js` | npm `@supabase/supabase-js`, `dist/umd/supabase.js` (MIT, `supabase-js-LICENSE.txt`) | 2.120.0 (npm integrity `sha512-OYTEJXaNElU3rx1lyIIsaA2kiGGN0yKDCWRhoYfL528hHyHAjiHaQw8Hulte+xRTaUkYLOCs2USyaGiL9xgRlA==`) | `41d8bb734a812c41b876a55beb410fe817b5f3910effa2c0cae5199efdd1e474` |
| `cosmo-bootstrap.min.css` | Quarto 1.7.32 compiled Bootstrap 5 + Bootswatch Cosmo (MIT), from `docs/site_libs/bootstrap/bootstrap-c1fac2584b48ed01fb6e278e36375074.min.css`, Google Fonts `@import` removed | Quarto 1.7.32 | `0f40a30e75904fbc4209277381b65f5e967a3143b807c14efb14f5a1f8613490` |
| `fonts/*.woff2`, `fonts/source-sans-pro.css` | npm `@fontsource/source-sans-pro` (SIL OFL 1.1, `fonts/OFL-LICENSE.txt`); weights 300/400/700, latin + latin-ext | 5.3.1 | — |

`annotation.html` loads the supabase-js bundle with Subresource Integrity
`sha384-52qrr4g2otI6DO3GY9aVkrMvpcIQmZsUFXzMF3SqV/x7cWDxfdXmNBaNj1lio1MV`.
If you replace the bundle, update the file name, this table and the `integrity`
attribute together.

To refresh (example):

```bash
npm pack @supabase/supabase-js@<version>     # in a scratch directory
tar xzf supabase-supabase-js-<version>.tgz
shasum -a 256 package/dist/umd/supabase.js
openssl dgst -sha384 -binary package/dist/umd/supabase.js | openssl base64 -A
```
