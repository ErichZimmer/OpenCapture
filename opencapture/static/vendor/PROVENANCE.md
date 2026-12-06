# Browser asset provenance

The files under `arcane-os/` are unmodified copies from the published `arcane-os` 0.97.1 package. OpenCapture loads the upstream HTMLImport element, modal component, stylesheets and their transitive browser dependencies. The import map follows the package's browser mappings. No JavaScript package installation or remote asset requests are required at runtime. [Arcane OS SDK](https://github.com/TheWizardNexus/arcane-os-sdk)

The SDK is licensed under AGPL-3.0-only. Its full license, notice and commercial licensing information are included. The copied strong-type 2.0.1, event-pubsub 6.1.1 and nested strong-type 2.0.0 sources retain their respective MIT license files. The upstream NOTICE also credits SDK components outside this selected distribution.

The four unmodified files under `uPlot/` come from [Arcane OS SDK commit 205c7de29dfd8b8b75e1a00d31073a981c73c01e, runtime/arcane/modules](https://github.com/TheWizardNexus/arcane-os-sdk/tree/205c7de29dfd8b8b75e1a00d31073a981c73c01e/runtime/arcane/modules). [uPlot 1.6.32](https://github.com/leeoniya/uPlot/tree/1.6.32) by Leon Sorokin supplies `uPlot.iife.min.js` and `uPlot.min.css` under the [MIT license](uPlot/uPlot.LICENSE.txt). The SDK's `ChartLibrary.js` loader is covered by the [Arcane AGPL-3.0-only license](arcane-os/LICENSE) and [notice](arcane-os/NOTICE).

`manifest.sha256` records all files in this vendor directory except the manifest itself. Paths are relative to this directory and hashes are over the original bytes.
