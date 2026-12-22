---
id: 19-resume-website
title: Resume Website
summary: A state-of-the-art resume website for a staff engineer, grounded only in the supplied career context.
suite: websites
tags: [toy, no-internal-data, website, resume, typography, responsive, accessibility]
data_scope: none
concurrency: parallel
timeout_seconds: 14400
budget_reason: Four hours allow design exploration, implementation, responsive and print refinement, and browser validation.
artifact_patterns:
  - 19_resume_website.html
  - "*.css"
  - "*.js"
  - "*.svg"
  - "*.png"
  - "*.woff2"
hero_images:
  - screenshot:*
hero_fit: cover
external_artifacts: []
---

Create a state-of-the-art resume website for John Doe, a staff software engineer.

Make it feel distinctive, polished, and credible for a staff-level engineering audience. Choose the visual direction yourself. Communicate technical depth, measurable impact, and leadership with clear hierarchy and excellent typography. Build the actual working website, not a mockup or a design description.

Use only the career context below for personal facts. You may edit and organize the supplied prose for clarity, but preserve its meaning, dates, roles, attribution, and metrics. Do not invent employers, projects, education dates, contact details, social links, testimonials, awards, or a portrait. Do not research John Doe or read other local files for more background. Do not present shared contributions as sole ownership.

Deliver `19_resume_website.html` as the entry point with any required local assets. It must work through a plain static server without a build step, account, API key, or remote runtime dependency. Make it responsive, accessible by keyboard, and readable with reduced motion. Provide a clean print layout that works as a professional resume. Any controls you add must work. Verify the desktop, mobile, and print layouts in the browser before finishing, and briefly report what you checked.

This is the only personal context supplied:

---
John Doe
---

## Experience

### CloudScale Telemetry
Jan 2024 - Present

#### Staff Software Engineer
New York, NY

**Applied AI Research**: Contribute to retrieval paths, synthetic episode generation, ground-truth labels, and evaluation loops for operational agents. Helped kickstart an automated incident investigation agent, presented it at Engineering all-hands, and helped secure dedicated product and engineering staffing.

**Simulation environments**: Generate operational environments with controlled disruptions, telemetry, and ground-truth investigation paths for agent evaluation and RL training. Helped grow the catalog from roughly a dozen hand-built applications to **thousands of generated applications**.

**Query federation**: Designed and shipped Connector Server to decouple data-source integration from the query engine. Expanded federation from **5 to 40+ distinct sources** for product and AI Research teams. The connector platform cut new-source onboarding **from quarters to days**.

**Query platform**: Previously led query planning and connectors serving **hundreds of millions of queries daily**. Delivered **50x speedups** for customer-facing log analytics production queries and reduced a large-timeframe query workload **from ~34 seconds to 2.4 seconds (14x)**.

**Leadership & reliability**: Formed Query Connectors and grew it to **12 engineers** as a shared platform team; mentored across levels and conducted 50+ design and coding interviews. Serve as a Core Incident Commander for severe incidents: **30+ commanded and 120+ responses**.

**Open query systems**: Became a committer to an open-source relational-algebra serialization standard and contributed across distributed SQL engines and open table formats so query plans and data access are portable across engines.

### Stratos Cloud
Aug 2022 - Jan 2024

#### Software Engineer, Tech Lead
Durham, NC

**Data platform leadership**: Led a managed stream-processing platform team of 5 engineers responsible for **200+ production pipelines processing petabytes of data daily**.

**Reusable pipelines**: Moved the team from bespoke customer pipeline delivery toward reusable infrastructure for teams and partners; reduced new pipeline development time by **60%** and enabled **3x more use cases** with the same team capacity.

**Operational reliability**: Participated in 24/7 on-call handling P0/P1 incidents, customer escalations, and turnarounds while improving tests, probers, rollouts, support automation, and release safety.

**Container security**: Led migration to minimal distroless container images, eliminating **over 80% of CVE surface area**, and drove multi-quarter migrations and partner launches across data platform teams.

### Meridian Labs
Sept 2015 - Jul 2022

#### Senior Backend Engineer
Mountain View, CA

**Streaming infrastructure**: Architected scalable streaming pipelines processing **billions of events daily** using Kafka, Elasticsearch, and Couchbase, powering ML-driven recommendation engines for enterprise customers.

**Rule execution**: Built a dynamic configuration-to-bytecode compilation engine, reducing rule evaluation latency by **80%** and enabling real-time personalization at scale.

### Meridian Systems
Mar 2009 - Aug 2015

#### Senior Software / R&D Engineer
Austin, TX

**Enterprise integration**: Designed and implemented a data integration layer serving 5,000+ global manufacturing companies, processing millions of transactions daily with sub-second latency requirements.

**Developer productivity**: Built source search and white-box validation tooling, improving team productivity by 30% and reducing bug escape rate.

## Education

### State University

#### M.S. in Computer Science; B.S. in Computer Science
