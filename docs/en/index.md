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
    details: Review items individually or in batches, batch re-identify pending items after updating rules, or let rules approve trusted sources automatically. Uncertain items wait for you, and identification errors can be corrected anytime.
    link: /en/user-guide#approval-corrections-and-re-identification
    linkText: Review and re-identify
  - title: Follow seasons and track missing episodes
    details: Subscribe to a season for automatic approval, enable subscriptions-only filtering, or block whole titles you no longer want. The episode-tracking plugin tracks library episodes and sends missing-episode reminders.
    link: /en/user-guide#subscriptions-and-blocking-titles
    linkText: Learn about subscriptions
  - title: Verify every transfer
    details: Supports 115 shares and ed2k cloud downloads. Saves a checkpoint before transferring; when the outcome is uncertain, verifies it instead of blindly submitting again.
    link: /en/user-guide#recover-from-transfer-or-organization-issues
    linkText: Understand task states
  - title: Local library index & automatic organization
    details: File media by type or two-level category with customizable naming templates. Enable the built-in local library index plugin (local_library) to read-only scan existing local disks or STRM + NFO folders for deduplication, collection trimming, and completion tracking.
    link: /en/deployment#mount-a-local-media-library-optional
    linkText: Mount a local library
  - title: Web setup, Telegram daily control
    details: Sign in to your personal Telegram account directly in the web console via QR code or verification code with automatic hot-switch and owner ID fill-in; manage daily approvals via the control Bot or external agents over MCP.
    link: /en/agents
    linkText: Explore the interfaces
---

<div class="home-showcase">
  <h2>Console preview: the Screening Desk</h2>
  <p class="intro">Built with a darkroom dark theme and a warm light theme (toggle appearance in the top bar to switch the Screening Desk theme). Review items with <code>J / K</code> navigation and <code>Enter</code> to approve, batch approve or batch re-identify pending items, refine metadata in the detail drawer, track season progress on a continuous 35mm episode rail, and browse your merged 115 and local library wall.</p>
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
      <figcaption>Media library: poster wall grouped by title (merging 115 and optional local library inventory), with category filters, view toggle, and hover metadata preview</figcaption>
    </figure>
  </div>
</div>

<div class="home-guide">
  <h2>Start with what you need to do</h2>
  <p class="intro">You do not need to fill in every setting or read the entire manual on day one. Start the containers, sign in to Telegram and 115 from the web console, get one item into your library, then gradually enable automation.</p>
  <div class="reading-paths">
    <a href="./quickstart.html"><strong>Deploying for the first time</strong><span>Prepare your accounts, start the stack, sign in to Telegram via web QR or verification code, add a source, and verify the first item in your library.</span><em>Get started in seven steps →</em></a>
    <a href="./user-guide.html"><strong>Already using Reelay</strong><span>Learn how approval, batch re-identification, subscriptions, and organization settings work in practice, and distinguish approved, queued, and added to library.</span><em>Read the everyday guide →</em></a>
    <a href="./faq.html"><strong>Something is not working</strong><span>Find help by stage, from opening the console and receiving messages to AI identification, 115 rate limits, and organization failures.</span><em>Browse 24 common questions →</em></a>
  </div>
  <div class="home-note"><strong>Know the limits first:</strong> Reelay does not provide a resource catalog, player, cloud-drive mount, or STRM generation. You must separately configure how your media server reads 115 files (though the built-in <code>local_library</code> plugin can read-only index existing local disks or STRM + NFO folders). These docs track the source code; check Releases and the changelog for what is included in a release image. <a href="./introduction.html#what-reelay-is-not">See the capability boundaries</a> · <a href="https://github.com/Derrors/reelay/releases">See released versions</a></div>
</div>
