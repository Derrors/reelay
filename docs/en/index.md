---
layout: home

title: From Telegram messages to your 115 media library
hero:
  name: Reelay
  text: From your message feed,<br>to your own media library
  tagline: A self-hosted Telegram → 115 media organizer. Identify, filter, review, and follow series. Let the background service handle repetitive transfers and renaming, while you stay in control.
  actions:
    - theme: brand
      text: Quick start
      link: /en/quickstart
    - theme: alt
      text: What is Reelay?
      link: /en/introduction
    - theme: alt
      text: GitHub
      link: https://github.com/Derrors/reelay

features:
  - title: Identify and filter incoming messages
    details: Monitor sources with your own Telegram account. AI or rules extract titles, seasons, episodes, and editions (including linked telegra.ph pages), then cross-check them against TMDB and file information.
    link: /en/user-guide#configure-sources
    linkText: Configure your sources
  - title: You decide what to save
    details: Review items individually or in batches, or let rules approve them automatically. Uncertain items wait for you, and identification errors can be corrected and reassessed.
    link: /en/user-guide#choose-your-processing-mode
    linkText: Choose a processing mode
  - title: Follow seasons and track missing episodes
    details: Subscribe to a season for automatic approval or enable subscriptions-only filtering. The episode-tracking plugin tracks library episodes and sends missing-episode reminders.
    link: /en/user-guide#subscriptions-and-blocking-titles
    linkText: Learn about subscriptions
  - title: Verify every transfer
    details: Supports 115 shares and ed2k cloud downloads. Saves a checkpoint before transferring; when the outcome is uncertain, verifies it instead of blindly submitting again.
    link: /en/user-guide#recover-from-transfer-or-organization-issues
    linkText: Understand task states
  - title: Organize folders and filenames
    details: File media by type or two-level category, with customizable naming templates. For conflicting versions, review manually, keep the existing file, keep both, or replace according to your preferences.
    link: /en/user-guide#save-directories-and-organization
    linkText: Set up organization
  - title: Configure on the web, manage in Telegram
    details: Use the management console for setup, troubleshooting, and one-click source upgrades, the control Bot for approvals and subscriptions, and MCP for external agents.
    link: /en/agents
    linkText: Explore the interfaces
---

<div class="home-showcase">
  <h2>Console preview: the Screening Desk</h2>
  <p class="intro">Built with a darkroom dark theme and a warm light theme (toggle appearance in the top bar to switch the Screening Desk theme). Review items with <code>J / K</code> navigation and <code>Enter</code> to approve, refine metadata in the detail drawer, track season progress on a continuous 35mm episode rail, and browse your library wall.</p>
  <div class="home-showcase-grid">
    <figure class="home-shot">
      <img class="reelay-shot-dark" src="../assets/desk-dark.webp" alt="Reelay Screening Desk (dark theme)" loading="lazy" />
      <img class="reelay-shot-light" src="../assets/desk-light.webp" alt="Reelay Screening Desk (light theme)" loading="lazy" />
      <figcaption>Screening Desk: pending queue, AI recommendation &amp; TMDB match, message excerpt, and recent-library rail (console UI is in Chinese)</figcaption>
    </figure>
    <figure class="home-shot">
      <img src="../assets/detail-dark.webp" alt="Reelay detail and correction drawer" loading="lazy" />
      <figcaption>Detail &amp; correction drawer: inspect TMDB metadata and adjust title, season, episodes, resolution, or 115 save directory</figcaption>
    </figure>
    <figure class="home-shot">
      <img src="../assets/subscriptions-dark.webp" alt="Reelay Series Subscriptions page" loading="lazy" />
      <figcaption>Series subscriptions: track stored, missing, and upcoming episodes per season on a 35mm rail, alongside suggestions and blocked titles</figcaption>
    </figure>
    <figure class="home-shot">
      <img src="../assets/library-dark.webp" alt="Reelay Media Library poster wall" loading="lazy" />
      <figcaption>Media library: poster wall grouped by title, with category filters, view toggle, and hover metadata preview</figcaption>
    </figure>
  </div>
</div>

<div class="home-guide">
  <h2>Start with what you need to do</h2>
  <p class="intro">You do not need to fill in every setting or read the entire manual on day one. Get one item into your library first, then gradually enable automation.</p>
  <div class="reading-paths">
    <a href="./quickstart.html"><strong>Deploying for the first time</strong><span>Prepare your accounts, start the console, add a source, and verify the first item in your library. Every step includes a success check.</span><em>Get started in seven steps →</em></a>
    <a href="./user-guide.html"><strong>Already using Reelay</strong><span>Learn how approval, subscription, and organization settings work in practice, and distinguish approved, queued, and added to library.</span><em>Read the everyday guide →</em></a>
    <a href="./faq.html"><strong>Something is not working</strong><span>Find help by stage, from opening the console and receiving messages to AI identification, 115 rate limits, and organization failures.</span><em>Browse 24 common questions →</em></a>
  </div>
  <div class="home-note"><strong>Know the limits first:</strong> Reelay does not provide a resource catalog, player, cloud-drive mount, or STRM generation. You must separately configure how your media server reads 115 files. These docs track the source code; check Releases and the changelog for what is included in a release image. <a href="./introduction.html#what-reelay-is-not">See the capability boundaries</a> · <a href="https://github.com/Derrors/reelay/releases">See released versions</a></div>
</div>
