# Vendored front-end files

The UI has no build step and no runtime network fetches, so the two third-party
assets it uses are committed here, byte for byte as published. Dependabot cannot
see them (they are not in a manifest), so they are updated **by hand** (see
"Updating" below). `tests/test_rl21_ui.py` fails if any file here differs from
the SHA-256 in this table, or if a file is added without a row.

| File | Package | Registry tarball | Upstream path | SHA-256 | Licence | Added |
|---|---|---|---|---|---|---|
| `bulma-1.0.4/bulma-no-helpers.min.css` | bulma@1.0.4 | https://registry.npmjs.org/bulma/-/bulma-1.0.4.tgz | `package/css/versions/bulma-no-helpers.min.css` | `a673eacac04db6283af918ba34d6ec7b6accbc1a75807beacf29ad50540a0e1f` | MIT | 2026-12-06 |
| `bulma-1.0.4/LICENSE` | bulma@1.0.4 | https://registry.npmjs.org/bulma/-/bulma-1.0.4.tgz | `package/LICENSE` | `fbe7d8ec18b72eded15d79ca73da5eef9e8e258f5f1aff83e4e993e69752279c` | MIT | 2026-12-06 |
| `geist-1.9.2/Geist-Variable.woff2` | geist@1.9.2 | https://registry.npmjs.org/geist/-/geist-1.9.2.tgz | `package/dist/fonts/geist-sans/Geist-Variable.woff2` | `3626eba547294501c8a4d662c7d9ea3b49734409a4c5a1ccf12fa86429b1687e` | SIL OFL 1.1 | 2026-12-06 |
| `geist-1.9.2/GeistMono-Variable.woff2` | geist@1.9.2 | https://registry.npmjs.org/geist/-/geist-1.9.2.tgz | `package/dist/fonts/geist-mono/GeistMono-Variable.woff2` | `5d93ee62680bbec1abc5405c2658311f9396f6f9a821ef8551ec463887e600d4` | SIL OFL 1.1 | 2026-12-06 |
| `geist-1.9.2/LICENSE.txt` | geist@1.9.2 | https://registry.npmjs.org/geist/-/geist-1.9.2.tgz | `package/LICENSE.txt` | `930853ee1daa68554d9e35c8a9175affb74f699fad9a5da6ee5ebe76379d9137` | SIL OFL 1.1 | 2026-12-06 |

Why these variants: `bulma-no-helpers` drops Bulma's ~1,000 utility classes
(`.mt-2`, `.is-flex`, ...) that the UI does not use; the Geist variable fonts are
one file per family instead of nine static weights.

## Updating (manual)

1. Find the new release: `npm view bulma version` / `npm view geist version`
   (or check the project's releases page). Read its changelog for variable renames:
   `app.css` overrides `--bulma-*` custom properties.
2. Download the tarball from the registry URL above with the new version in it
   (`curl -LO ...`), unpack it in an empty scratch directory (never inside the
   repo), and check the tarball against the registry's `dist.integrity`
   (`npm view bulma@<version> dist.integrity`). That value is
   `sha512-<base64>`, so compare it with
   `echo "sha512-$(openssl dgst -sha512 -binary <file>.tgz | base64)"`, not with
   `shasum -a 256`.
3. Copy the files listed in the table from the "Upstream path" column into a
   **new** `bulma-<version>/` or `geist-<version>/` directory, remove the old
   directory, and update the paths in `index.html` (`<link>`s) and `css/app.css`
   (`@font-face` `url(...)`).
4. Update every row of this table (version, tarball URL, SHA-256, date).
5. Run `python -m unittest discover -s tests` and load every view in a browser
   with the console open; any "Content Security Policy" message is a regression.
6. Scanners: the files are not in a package manifest, so Trivy/Dependabot will
   not flag a CVE in them. Re-check the upstream advisories when you update.
