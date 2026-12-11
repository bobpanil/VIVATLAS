Client for a self-hosted [VIVATLAS](https://github.com/bobpanil/VIVATLAS) server — a catalogue of the skills, agents and MCP servers in your Git repositories. The app is Apache-2.0; the server it talks to is source-available under BSL 1.1, hence the NonFreeNet anti-feature. Fastlane metadata is in the repository. Verified locally with `fdroid build` (com.vivatlas.app_5.apk produced from tag `android-v1.4`).

### Required

* [x] The app complies with the [inclusion criteria](https://f-droid.org/docs/Inclusion_Policy)
* [x] The original app author has been notified (and does not oppose the inclusion) — I am the author
* [x] All related fdroiddata and RFP issues have been referenced in this merge request — there are none
* [x] Builds with `fdroid build` and all pipelines pass
* [x] There is an issue tracker and contact info of the author so that we can report bugs and contact the author

### Strongly Recommended

* [x] The upstream app source code repo contains the app metadata (summary/description/images/changelog/etc) in a Fastlane folder structure
* [x] Releases are tagged and auto update is enabled (`UpdateCheckMode: Tags ^android-v`, `AutoUpdateMode: Version`)

### Suggested

* [ ] External repos are added as git submodules instead of srclibs — not applicable, none used
* [ ] Enable Reproducible Builds — No, I don't want this.
* [ ] Multiple apks for native code — not applicable, no native code

/label ~"New App"
