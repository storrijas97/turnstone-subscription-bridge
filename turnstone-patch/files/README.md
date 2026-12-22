# Full modified Turnstone files

These are complete copies of the five Turnstone files changed by
[`../0001-subscriptions.patch`](../0001-subscriptions.patch), at the patch's final state.
They are here so the Subscriptions UI and console code can be read on GitHub without
applying the patch. The patch is still the way to add the change to Turnstone; these
copies are for reading.

| File | What to look for |
|---|---|
| [`turnstone/console/static/index.html`](turnstone/console/static/index.html) | the `models-tab-subscriptions` button and the `models-subscriptions-section` panel |
| [`turnstone/console/static/admin.js`](turnstone/console/static/admin.js) | the `Models > Subscriptions` section: `loadSubscriptions`, `_renderSubscriptions`, `_subsModelList` |
| [`turnstone/console/server.py`](turnstone/console/server.py) | the `Subscriptions:` block after `admin_model_reload`, its routes, and the auto-sync task in `_lifespan` |
| [`turnstone/core/settings_registry.py`](turnstone/core/settings_registry.py) | the `subscriptions` section at the end of the registry |
| [`tests/test_subscriptions_console.py`](tests/test_subscriptions_console.py) | new tests |

Base: [turnstonelabs/turnstone](https://github.com/turnstonelabs/turnstone) `main` at
`3f3adc8c`, plus the three patch commits (the same as the
[`subscriptions` branch of the fork](https://github.com/storrijas97/turnstone-sub-bridge/tree/subscriptions)). Turnstone is Copyright its authors
and licensed under the Apache License 2.0 ([`../../LICENSE`](../../LICENSE)); its
`NOTICE` file is reproduced in [`NOTICE`](NOTICE). The additions are under the same license.
