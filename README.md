# brew-cooldown

Give new Homebrew updates a little time to settle.

`brew-cooldown` upgrades a Homebrew package only once its candidate is **3 days
old** by default (`--days N`), counted from its publication in the official tap
(or, for third-party taps, from when this tool first saw it). It checks
dependencies, supports formulae, casks, and third-party taps, and previews by
default.

Why: a compromised release can reach your machine before anyone spots it. Waiting
gives maintainers and researchers time to detect and withdraw it; malicious
releases are usually pulled within hours to two days, which is why the default
is 3 days rather than a week. Every day of waiting also delays security fixes. William
Woodruff's [We should all be using dependency cooldowns](https://blog.yossarian.net/2025/11/21/We-should-all-be-using-dependency-cooldowns)
is a good introduction. Homebrew has no general upgrade cooldown of its own
([#21129](https://github.com/Homebrew/brew/issues/21129),
[#22000](https://github.com/Homebrew/brew/issues/22000)); npm has
[`min-release-age`](https://docs.npmjs.com/cli/install/#min-release-age).

## Get started

Needs Python 3.10+ and Homebrew; no Python dependencies.

```sh
git clone https://github.com/flutterrausch/brew-cooldown.git
cd brew-cooldown
brew update && ./brew-cooldown            # preview
brew update && ./brew-cooldown upgrade    # apply eligible upgrades
./brew-cooldown --help                    # options, examples, caveats
```

Optionally `pipx install .` to put `brew-cooldown` on your PATH. In update scripts,
replace `brew upgrade` with `brew update && brew-cooldown upgrade`.

**Early-stage:** previews checked on macOS with Homebrew 6.0.22–7.0.15; actual
upgrades through the tool are not yet tested end to end.

Tests:

```sh
python3 -m unittest discover -s tests -v
```
