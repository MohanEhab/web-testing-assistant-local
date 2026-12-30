# Third-party notices

The [personal evaluation license](LICENSE) covers the original host software and documentation. The following components keep their own terms.

| Included component | Source and terms |
| --- | --- |
| Prompt Evidence Guard policy | [Policy](wta/vendor/prompt_evidence_guard/policy.py) and [MIT license](wta/vendor/prompt_evidence_guard/LICENSE) |
| htmx 2.0.4 | [Distribution](https://cdn.jsdelivr.net/npm/htmx.org@2.0.4/dist/htmx.min.js) in [web/static/vendor](web/static/vendor/htmx.min.js), BSD Zero Clause, reproduced below |
| Lucide 1.72.0 | [Icon paths](web/templates/partials/macros.html) from lucide-static. [ISC license including the Feather MIT notice](web/static/vendor/LUCIDE-LICENSE.txt) |
| Atkinson Hyperlegible Next | Braille Institute, Latin variable font via Fontsource 5.3.0. [SIL Open Font License 1.1](web/static/vendor/fonts/AtkinsonHyperlegibleNext-OFL.txt) |
| Atkinson Hyperlegible Mono | Braille Institute, Latin variable font via Fontsource 5.3.0. [SIL Open Font License 1.1](web/static/vendor/fonts/AtkinsonHyperlegibleMono-OFL.txt) |

The [architecture diagram credits](media/diagram-notices.md) list the sources and terms for the product marks. The Inter and IBM Plex Mono font credits also cover the README figures and captions.

The [file manifest](MANIFEST.sha256) records the SHA-256 digest of each distributed file except the manifest itself.

## htmx · BSD Zero Clause

Permission to use, copy, modify, and/or distribute this software for any purpose with or without fee is hereby granted.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

## Separately installed software and services

Python, the [pinned packages](requirements.txt) and Chromium are installed separately under their own terms. The optional [Horizon Labs classifier](https://huggingface.co/Horizon-Labs/prompt-injection-guard-base) is disabled by default. No model files ship here. Enabling it downloads files including its Apache 2.0 license and the notice covering the mmBERT base model. Live model providers and third-party sites have their own terms and may charge for use.
