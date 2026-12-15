# Web Awesome subset

Web Awesome 3.16.0, vendored from the official npm package for offline use in Cola.

Included components: `wa-button`, `wa-checkbox`, `wa-dialog`, `wa-input`, `wa-option`, `wa-select`, `wa-textarea`, `wa-tree`, and `wa-tree-item`, plus their transitive JavaScript modules and the default theme stylesheets. No CDN or runtime package manager is required.

For the tree, copy the `WaTree` module referenced by `dist-cdn/components/tree/tree.js` and its transitive imports, keeping the existing checkbox registration. This includes the bundled Lit context dependency.

Source: https://webawesome.com/docs/
License: MIT. See `LICENSE.md`.
