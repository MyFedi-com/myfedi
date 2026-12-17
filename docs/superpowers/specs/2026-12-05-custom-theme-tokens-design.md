# Custom themes in the modern UI: token set counterparts and one theme choice

Status: APPROVED 2026-12-05 (CM1-CM4, §2). Built 2026-12-05 on `feat/custom-theme-tokens`; see §8.

Date: 2026-12-05. Builds on custom themes (`2026-11-18-custom-themes-design.md`, CT1-CT9), theme code
(`2026-11-18-theme-code-import-export-design.md`) and the modern UI (`2026-11-29-modern-ui-design.md`, MU1-MU28),
in particular §5 (design tokens) and §7.2 (token set counterparts of the shipped themes).

**Terms.** As in the specs above. A theme's *counterpart* is the token set the modern UI uses for it: for a shipped
theme the file `app/tokens/classic/<name>.tokens.json` (P7); for a custom theme a stored token set (§3.1).
A *theme choice* is a `theme` column: `User.theme`, `Community.theme`, `DomainBranding.default_theme`,
`Site.default_theme`.

## 1. Intent

This extends the existing design rather than reversing it. MU11 keeps classic stylesheets out of the modern UI, and
that still holds. A custom theme reaches the modern UI the way a shipped theme already does (§7.2): through a token
set counterpart.

Two problems today:
1. **A domain's custom themes do nothing in the modern UI.** A theme holder who built one for their domain has no
   way to give modern UI visitors that look, short of rebuilding it by hand in the domain's token set.
2. **The modern UI shows a picker that does nothing in it.** Modern settings show the classic theme drop-down, with
   a hint that it applies only to the classic UI. The compatibility shell's community edit page shows the classic
   community theme drop-down as well. A control that has no effect on the page you are using is a usability defect
   (usability guide: every control on a screen acts on that screen).

## 2. Owner rulings (2026-12-05)

| # | Ruling |
|---|---|
| CM1 | **The modern UI shows no classic theme picker.** Where the modern UI offers a theme choice, it offers modern themes: token sets. |
| CM2 | **A custom theme's counterpart is seeded from its base theme's counterpart**, or from the source theme's counterpart when a custom theme is copied. Existing custom themes are seeded the same way. Holders then adjust it in the editor or the customizer. |
| CM3 | **Each layer is the owner's own token set, else its theme choice's counterpart** (§3.2), for shipped and custom themes alike, including the visible change for owners who picked a shipped theme. |
| CM4 | **The modern theme choice is radio cards with swatches** (§3.3). |

## 3. Design

### 3.1 A custom theme's counterpart

- A new token set owner kind, `theme`, whose `owner_id` is the `custom_theme.id`. It uses the existing `token_set`,
  `token_set_version` and `token_asset` tables unchanged: drafts, publishing, history, rollback, contrast checks and
  uploaded fonts and images all work as for any other set (modern UI §5.2, §5.4).
- **Seeding (CM2).** A counterpart is created, published, at the same moment as its custom theme:
  - copying a shipped theme: its `classic/<name>.tokens.json`; for `piefed`, the modern defaults
    (`default.tokens.json`);
  - copying a custom theme: the source's published counterpart and its token assets (copied, not shared, as the
    theme's own files are);
  - importing an archive (theme code spec): the archive's `tokens.json` if present and valid, else as copying its
    base theme. Export adds `tokens.json`.
  - A data migration seeds every existing custom theme from its base theme.
- **Who edits it:** the theme's holders (CT4): `edit domain branding` on the theme's domain, or for the first
  domain `change instance settings`. `may_edit('theme', …)` checks this, and the token set API, the plain-form
  editor and the customizer's OAuth scopes accept the new kind. Publishing and rollback are entered in the domain's
  moderation log beside the theme's other changes (custom themes §3.5).
- **Visibility:** a `theme` counterpart is served only on its theme's domain (CT3); elsewhere its stylesheet is a
  404, like the theme's CSS. A retired theme's counterpart still serves (CT9).
- **Deleting** a custom theme deletes its counterpart, versions and token assets (CT7's in-use check comes first).
- The Themes admin page (custom themes §3.5) gains, per custom theme, **Edit modern look**: the plain-form editor,
  and **Customize** when a customizer URL is configured. Shipped themes show **View modern look** (read-only).

### 3.2 One theme choice, rendered in either UI

A theme choice keeps meaning one theme. The classic UI renders its stylesheet, as today; the modern UI renders its
counterpart. Each token layer (modern UI §5.3) becomes "the owner's own set, else its theme choice's counterpart":

| Layer | Own set (unchanged) | Else, new |
|---|---|---|
| 2 domain | the domain's token set | the counterpart of the domain's default theme (`DomainBranding.default_theme`, then `Site.default_theme`, as `current_theme` resolves it) |
| 3 context, local community | the community's token set | the counterpart of `Community.theme` |
| 3 context, remote community | none | the shipped counterpart, as P7 already does (MU9, MU18) |
| 4 user | the user's own token set | the counterpart of `User.theme` |

- `piefed`, an unset choice, and a choice that does not count here (custom themes §3.4: another domain's, gone)
  give nothing: the layer is empty, as today.
- The viewer's "show community themes" setting and the logged-out rules (MU28) apply to the context layer exactly
  as they do to an own set. MU5 is unchanged: the viewer's settings layer still wins.
- **Why an own set wins:** it was made for this owner in the modern UI on purpose; the theme choice is the fallback.
  The theme picker says so when an own set exists (§3.3).
- **Visible change:** a domain, community or user who picked a shipped theme now sees its counterpart in the modern
  UI, where today they see the defaults. This is the intended effect: their choice now holds in both UIs.

### 3.3 Pickers (CM1)

- **Modern settings** (`ui/modern/user/edit_settings.html`): the classic `theme` drop-down and its "classic
  interface's theme" hint are removed. In their place, a **Theme** group of radio cards, one per theme the user may
  choose here (the same list as `theme_list()` plus the domain's custom themes, retired ones as custom themes §3.4).
  Each card shows the theme's name and a swatch of its counterpart's surface, text and accent colours in the
  viewer's scheme, so the choice is visible before saving. It is a native radio group: works without JavaScript,
  keyboard and screen reader use as for any radio group, with the swatch's colours also named in text. It posts the
  same `theme` field, so the classic UI follows the choice.
  - Under it, the existing **Your own theme** link. When the user has a published own set, the group's hint says
    "Your own theme is in use and replaces the theme picked here" with a link to it and to reset it.
- **Community settings in the modern UI:** the compatibility shell's community edit form drops its `theme` field
  when the modern UI renders it (the field's value is kept on save). The modern community **Appearance** page
  (`ui/modern/community/appearance.html`) gains the same Theme radio cards for `Community.theme`, with the same
  validation as the classic form (`community_theme_list`), above its existing "Colours, type and spacing" link.
- **Classic UI:** unchanged. Its pickers keep their drop-downs and the "(custom)" and "(retired)" labels.
- **Admin pages** (site settings, a domain's branding): the default theme field stays, since it is now the default
  in both UIs; its label becomes "Default theme (both interfaces)". These pages render in the compatibility shell.
- **API:** unchanged. Theme choices are still the same identifiers.

### 3.4 Federation

Unchanged. A community still federates its base theme's name for a custom theme (custom themes §3.9), and a remote
server running this UI shows that shipped theme's counterpart. Federating a token set stays a later extension
(modern UI §7.2).

## 4. Non-goals

- Converting a custom theme's CSS into tokens automatically (CM2 chose seeding from the base).
- Keeping a counterpart in step with later edits to the theme's CSS, or the reverse. They are edited separately.
- Classic stylesheets or theme code in the modern UI (MU11).
- New permissions: holders are custom themes CT4's.

## 5. Constraints

- Deployment agnostic; no visible change in the classic UI; shipped themes and their counterparts byte-identical.
- Project rules: TDD, one commit per task, 100% changed-line and branch coverage, `coverage_floors.ini` only rises,
  invalid input a 400, fuzz seeds for new or changed routes, axe and visual regression for the changed modern pages,
  ruff clean.
- Upstream mergeability: additive owner kind and templates; edits to upstream files are limited to the classic
  community edit form's field removal in the modern shell.

## 6. Proposed tasks

1. Owner kind `theme`: `KINDS`, `owner_visible`, `may_edit`, assets, the stylesheet route, the API and OAuth
   scopes; tests for every refusal.
2. Seeding on create, copy and import; deletion; export's `tokens.json`; the data migration for existing themes.
3. Layer fallback (§3.2) in `token_stylesheets`, with the custom-theme and shipped-theme cases per layer.
4. Modern settings: Theme radio cards with swatches; the own-set hint; removal of the classic drop-down.
5. Community: the Appearance page's Theme cards; the compatibility shell's edit form without `theme`.
6. Admin Themes page: Edit modern look / Customize / View modern look; the moderation log entries; the admin label.
7. Docs: `docs/CHANGES-since-v1.9.6.md`, the custom themes and modern UI specs' cross-references; the customizer
   (outside this repository) learns the `theme` kind.

## 7. Owner questions

Answered 2026-12-05: Q1 (CM3), Q2 (CM4). No questions open.

## 8. As built (2026-12-05)

Where the build differs from §3, or settles what §3 left open:

- **Layers.** A counterpart's stylesheet takes the layer it is linked into: `/tokens/theme/<id>.css?v=…&layer=domain|user`
  and `/tokens/classic/<name>.css?v=…&layer=…`; no `layer` is `context`, so P7's URLs are unchanged. Any other value is
  a 404. A theme's set alone (its editor, its preview) compiles as a domain's look.
- **Domain default:** the domain's own default theme, else the first domain's, the first that counts there
  (`domain_default_theme`, shared with `current_theme`).
- **Preview:** a theme holder's classic preview (custom themes §3.5) also shows in the modern UI, as the counterpart in
  the user layer, over the holder's own.
- **Swatches** are decoration (`aria-hidden`): the theme's name is each card's label, so the colours are not also
  named in text. Each card has a light and a dark swatch; CSS shows the one for the page's scheme. They are SVG
  rectangles, so no inline style is needed.
- **Archives:** `tokens.json` carries the published look but not its uploads; a look that names an upload imports as
  its base theme's (§3.1's fallback). A malformed `tokens.json` (not JSON, not an object) refuses the archive; a set
  that does not pass is not an error, it falls back. Re-importing a theme with the CLI keeps the look it has.
- **Copies of uploads** whose stored file is gone are left out with a warning; a look naming one then seeds from the
  base.
- **Shipped themes** get no "View modern look" button: their counterparts are fixed files, shown by the swatches.
- **Community create** in the modern UI stores the column's default theme (none); the community's Appearance page sets
  it. A community whose stored theme is no longer offered keeps it until a moderator picks another.
- **Also fixed:** custom theme moderation log links were stored with a leading `/`, which the log wrote as
  `//admin/…`, a link to another host; now relative, and migration `a9d2e6f4c8b1` corrects stored ones.

