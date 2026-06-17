# PathUp Backend Architecture Documentation

## 1. System Overview

PathUp is a high-performance college discovery platform designed to serve comprehensive educational data contextually, rapidly, and securely.

The PathUp backend serves as a headless API engine for a server-rendered Next.js frontend. It moves beyond standard monolithic Django practices by distributing workloads across specialized components: managing complex relational data in MySQL, handling high-frequency analytics and ranking completely in-memory via Redis, delegating heavy aggregation and search indexing tasks to background Celery workers, and exposing hyper-fast, SEO-optimized endpoints via Django REST Framework (DRF).

### Main Architectural Layers
1. **API Gateway & Business Logic Layer**: Django + DRF handles routing, permissions, and orchestration of data fetching.
2. **Primary Data Layer**: MySQL acts as the ultimate source of truth for normalized, relational college data.
3. **High-Speed Cache & Analytics Layer**: Redis provides microsecond access to pre-computed datasets, ranking calculations, and high-frequency counters.
4. **Search Layer**: Meilisearch provides typo-tolerant, instant-as-you-type search capabilities.
5. **Asynchronous Execution Layer**: Celery handles tasks that would block web requests, protecting the APIs from latency spikes.

### System Architecture Diagram

```mermaid
graph TD
    User(["🌐 User / Browser"])
    CDN["☁️ Cloudflare CDN"]
    Next["⚛️ Next.js App Router"]

    subgraph Django Application Tier
        Gunicorn["🦄 Gunicorn Web Server"]
        Django["🐍 Django / DRF Application"]
        CeleryWorker["⚙️ Celery Workers"]
        CeleryBeat["⏰ Celery Beat Scheduler"]
    end

    subgraph Data Tier
        Redis[("🔴 Redis - Cache, Analytics, Rankings")]
        MySQL[("🐬 MySQL - Primary DB")]
        Meili[("🔍 Meilisearch - Search Index")]
    end

    subgraph Monitoring
        Sentry["🛡️ Sentry - Error Tracking"]
    end

    User <--> |"Static Assets"| CDN
    User <--> |"Page Requests"| Next
    Next <--> |"REST API Calls"| Gunicorn
    Gunicorn <--> Django

    Django <--> |"Cache Check / Rankings / Counters"| Redis
    Django <--> |"Read/Write Source of Truth"| MySQL
    Django <--> |"Fuzzy Search Queries"| Meili

    Django -.-> |"Queue Background Task"| Redis
    CeleryWorker <--> |"Consume Tasks"| Redis
    CeleryWorker --> |"Push Index Updates"| Meili
    CeleryWorker --> |"Read Aggregates"| MySQL
    CeleryBeat -.-> |"Trigger Scheduled Jobs"| CeleryWorker

    Django -.-> |"Log Errors"| Sentry
```

### Workflow: College Page View

```mermaid
sequenceDiagram
    participant U as User/Next.js
    participant D as Django API
    participant R as Redis
    participant DB as MySQL

    U->>D: GET /api/colleges/iit-bombay/
    D->>R: EXISTS view_guard:42:203.0.113.195
    R-->>D: 0 (not exists)
    D->>R: SETEX view_guard:42:203.0.113.195 300 1
    D->>R: HINCRBY view_counts:2026-03-16 42 1
    D->>DB: SELECT college + courses + accreditations WHERE slug='iit-bombay'
    DB-->>D: Full College Object
    D-->>U: 200 OK (Serialized JSON)
```

### Workflow: Search Request

```mermaid
sequenceDiagram
    participant U as User/Next.js
    participant D as Django API
    participant M as Meilisearch
    participant DB as MySQL

    U->>D: GET /api/colleges/search/?q=enginering
    D->>M: POST /indexes/colleges/search {"q": "enginering"}
    M-->>D: {"hits": [{"id": 45}, {"id": 12}, {"id": 89}]}
    Note over M: Typo corrected to "Engineering"
    D->>DB: SELECT * FROM colleges WHERE id IN (45, 12, 89)
    DB-->>D: 3 College Objects
    D-->>U: 200 OK (Serialized Results)
```

### Workflow: Trending Ranking Update (Background)

```mermaid
sequenceDiagram
    participant Beat as Celery Beat
    participant W as Celery Worker
    participant R as Redis
    participant DB as MySQL

    Beat->>W: Trigger calculate_trending_scores (every 6h)
    W->>R: KEYS view_counts:2026-03-*
    R-->>W: [view_counts:2026-03-16, ..., view_counts:2026-03-10]
    W->>R: HGETALL view_counts:2026-03-16
    R-->>W: {42: 150, 7: 80, 101: 220}
    Note over W: Apply decay: today=1.0, yesterday=0.85, ...day7=0.1
    W->>DB: SELECT id, rating, review_count FROM colleges
    DB-->>W: All college metrics
    Note over W: Score = (DecayedViews*0.5) + (Rating*0.3) + (Log(Reviews)*0.2)
    W->>R: DEL rankings:trending:global
    W->>R: ZADD rankings:trending:global {score} {college_id} ...
    W->>R: ZADD rankings:trending:city:mumbai {score} {id} ...
    W->>R: DEL view_counts:2026-03-09 (cleanup old keys)
```

### Workflow: SEO Landing Page Request

```mermaid
sequenceDiagram
    participant G as Googlebot/Next.js
    participant D as Django API
    participant R as Redis

    G->>D: GET /api/seo/cities/pune/
    D->>R: GET seo:city:pune
    R-->>D: {"city":"Pune","total_colleges":142,"avg_rating":3.8,"seo":{...},...}
    D->>R: ZREVRANGE rankings:trending:city:pune 0 9
    R-->>D: [45, 12, 89, ...]
    Note over D: Generate JSON-LD ItemList from top colleges
    D-->>G: 200 OK (Stats + SEO Metadata + JSON-LD)
    Note over G: Next.js injects meta tags + JSON-LD into HTML head
```

### Workflow: SEO Pre-Aggregation (Background)

```mermaid
sequenceDiagram
    participant Beat as Celery Beat
    participant W as Celery Worker
    participant DB as MySQL
    participant R as Redis

    Beat->>W: Trigger precompute_seo_aggregates (every 6h)
    W->>DB: SELECT state, COUNT(*), AVG(rating) FROM colleges GROUP BY state
    DB-->>W: State aggregate rows
    loop For each state
        W->>DB: SELECT ownership_type FROM colleges WHERE state='...'
        W->>DB: SELECT city, COUNT(*) FROM colleges WHERE state='...' TOP 5
        Note over W: Build JSON with stats + auto-generated meta tags
        W->>R: SET seo:state:{name} {json_blob}
    end
    W->>R: SET seo:state:all {index_json}
    W->>DB: SELECT city, state, COUNT(*), AVG(rating) FROM colleges GROUP BY city
    DB-->>W: City aggregate rows
    loop For each city
        Note over W: Build JSON with stats + meta tags
        W->>R: SET seo:city:{name} {json_blob}
    end
    W->>R: SET seo:city:all {index_json}
```

---

## 2. Technology Stack

*   **Django + Django REST Framework (DRF)**
    *   **Role**: Core web framework and API provider.
    *   **Why**: Django's ORM is unmatched for mapping complex relational data (like Courses, Degrees, Specializations, and Colleges). DRF provides robust serialization, validation, and content negotiation.
*   **MySQL**
    *   **Role**: Primary relational database.
    *   **Why**: Provides ACID compliance, enforcing strict referential integrity across the deep, many-to-many relationships inherent to educational data structures (e.g., [CollegeCourse](pathup_backend/colleges/models.py#L209-L237)).
*   **Redis**
    *   **Role**: Multi-purpose in-memory datastore (Caching, Pub/Sub, Sorted Sets for Ranking, Counters for Analytics).
    *   **Why**: MySQL struggles with atomic row updates at 1,000 requests/second (e.g., counting page views). Redis handles this effortlessly and provides advanced native structures like `ZSET` which naturally power leaderboard/trending logic.
*   **Meilisearch**
    *   **Role**: Primary search engine.
    *   **Why**: Unlike ElasticSearch which requires significant tuning, Meilisearch is built specifically for user-facing, typo-tolerant search in Next.js/Django stacks, providing instant results without full table scans.
*   **Celery & Celery Beat**
    *   **Role**: Background task queue and cron-scheduler.
    *   **Why**: Prevents HTTP timeouts by moving time-intensive tasks (building JSON-LD stats, indexing search documents, calculating decayed ranking scores) out of the request-response cycle.
*   **Sentry & Structured Logging**
    *   **Role**: Observability and error tracking.
    *   **Why**: Silently crashing APIs damage SEO. Sentry instantly reports unhandled exceptions and performance bottlenecks, while structured JSON logging acts as the audit trail.

---

## 3. Backend Architecture

### Design Philosophy: Modular Monolith
The PathUp backend runs as a single Django deployment (monolith) but is internally decoupled into specific domains (e.g., core CRUD, search integration, ranking, SEO aggregation) to manage complexity without the deployment overhead of microservices.

### Component Interaction Flow
When an API request arrives at Gunicorn/Django:
1. Is it a **read-heavy generalized request** (e.g., "Top Colleges in Pune")? Django pulls a pre-computed JSON string directly from **Redis**.
2. Is it a **fuzzy text search**? Django proxies the query to **Meilisearch**, maps the returned IDs, and hydrates lightweight models from MySQL.
3. Is it a **specific entity view** (e.g., viewing an individual College)? Django fetches the deep relational object from **MySQL**, then *asynchronously* fires a Redis `HINCRBY` counter update without blocking the response.

---

## 4. Data Storage Structure

### MySQL Structure
Stores strict relational schemas.
*   **Core Entities**: [College](pathup_backend/colleges/models.py#L146-L196), [University](pathup_backend/colleges/models.py#L4-L15), [Course](pathup_backend/colleges/models.py#L122-L145), [Stream](pathup_backend/colleges/models.py#L58-L78), [Degree](pathup_backend/colleges/models.py#L101-L121), [Specialization](pathup_backend/colleges/models.py#L79-L100).
*   **Pivot Data**: [CollegeCourse](pathup_backend/colleges/models.py#L209-L237) instances storing specific tuition fees, seat intents, and entrance exam requirements per college per course.
*   **Supporting Data**: [Accreditation](pathup_backend/colleges/models.py#L26-L35), [Facility](pathup_backend/colleges/models.py#L16-L25), [StudentReview](pathup_backend/colleges/models.py#L313-L340).
*   *Why*: Required for strong foreign-key constraints and data integrity on the "source of truth".

### Redis Structure
Stores ephemeral, calculated, or atomic state.
*   **Counters**: `view_counts:{date}` (Hashes storing college views for a specific day).
*   **Guards**: `view_guard:{college_id}:{ip}` (Expiring keys preventing IP abuse).
*   **Sorted Sets (Leaderboards)**:
    *   `rankings:trending:global`
    *   `rankings:trending:city:{city}`
    *   `rankings:trending:state:{state}`
*   **Pre-computed JSON (SEO)**: `seo:city:{city}`, `seo:course:{course}`.

### Meilisearch Structure
Stores flattened, denormalized JSON documents representing [Colleges](pathup_backend/colleges/seo_views.py#L103-L167). Strips away relational mappings to allow blazing-fast text indexing on fields like Name, City, State, and Course Titles.

---

## 5. Caching Layer

Redis acts as the central caching mechanism, supplemented by Django's native view caching.

*   **Django View Caching (`@cache_page`)**: Highly static APIs (like global lists or sitemaps) are cached at the HTTP response level for 24 hours.
*   **TTL Policies**: 
    *   SEO string/metadata aggregates: Auto-refreshed by Celery every 6 hours (implicit TTL).
    *   Search/Filter query results: LRU cache (Least Recently Used) with a rolling 1-hour expiration to conserve memory during varied user searches.
*   **Invalidation Logic**:
    *   Detail pages invalidate immediately via Django Signals (`post_save` on [College](pathup_backend/colleges/models.py#L146-L196)).
    *   Heavy aggregated APIs (like City top 10s) rely on the 6-hour cron sweep rather than complex, expensive on-write invalidation trees.

---

## 6. Search Architecture

*   **Fields Indexed**: College Name, City, State, Stream Names, University Name.
*   **Trigger**: A Django `post_save` signal on the [College](pathup_backend/colleges/models.py#L146-L196) model fires a Celery task that pushes a denormalized JSON payload of the college directly to the Meilisearch index.
*   **Query Lifecycle**: Next.js asks `GET /api/colleges/search/?q=enginering`. Django asks Meilisearch. Meilisearch corrects the typo to "Engineering", scores relevance, and returns `[45, 12, 89]`. Django fetches those 3 IDs from MySQL in one optimal `IN` query.

---

## 7. Background Jobs (Celery & Celery Beat)

All jobs execute asynchronously outside the web server thread.

*   **Task Queues**: Separated into `default` (general chores) and `search_indexing` (to prevent search cluster timeouts from blocking email tasks, for example).
*   **Celery Beat (Cron)**: 
    *   Every 6 Hours: [calculate_trending_scores](pathup_backend/colleges/tasks.py#L52-L172) evaluates all view hashes from the past week and applies a time-decay algorithm to rebuild the Redis leaderboards.
    *   Every 6 Hours: [precompute_seo_aggregates](pathup_backend/colleges/tasks.py#L177-L259) calculates averages and counts for all cities and states, caching the JSON responses.
    *   Daily: Cleans up orphaned analytics older than 7 days.

---

## 8. Trending & Ranking Engine

A high-performance system for generating "Popular Right Now" lists without crushing the database.

1.  **View Tracking**: The [CollegeDetailAPIView](pathup_backend/colleges/views.py#L65-L107) executes a non-blocking Redis `HINCRBY` on a daily hash map whenever a college is viewed.
2.  **Anti-Abuse**: Before counting, it sets a 5-minute expiring Redis key scoped to the user's IP. If the key exists, the view is ignored (protecting against bot spam).
3.  **Calculation Process (Time Decay)**: Celery pulls the last 7 daily hashes. Views from today are multiplied by `1.0`. Views from 7 days ago are multiplied by `0.1`.
4.  **Final Formula**: `Score = (Decayed Views * 0.5) + (Rating * 0.3) + (Log(Reviews) * 0.2)`.
5.  **Storage**: The result is pushed into `ZADD rankings:trending:global {score} {id}`, automatically sorting the list in memory.

---

## 9. SEO Data Layer

A dedicated architectural slice optimized exclusively for feeding Next.js bots.

*   **Pre-aggregated Stats**: Instead of counting "Total Engineering Colleges in Pune" on every request, Celery calculates this nightly. The `/api/seo/cities/pune/` API simply serves the pre-calculated JSON block from Redis.
*   **Auto-Metadata Generation**: The backend injects `meta_title`, `meta_description`, and `canonical_url` directly into the JSON.
*   **JSON-LD Structured Data**: Uses [pathup_backend/colleges/seo_schema.py](pathup_backend/colleges/seo_schema.py) to recursively generate Schema.org `EducationalOrganization` and `ItemList` blocks for Google's Knowledge Graph.
*   **Dynamic Sitemaps**: `/api/sitemap/` provides paginated, chunked URLs (1,000 per page) to prevent payload timeouts on giant databases, tied together by a sitemap index API.

---

## 10. API Structure

APIs are logically grouped by functionality:
*   **Core CRUD**: `/api/colleges/` (List/Create), `/api/colleges/<slug>/` (Detail).
*   **Search**: `/api/colleges/search/` (Proxy to Meilisearch).
*   **Trending**: `/api/colleges/trending/` (Reads directly from Redis ZSets).
*   **SEO/Landing**: `/api/seo/cities/`, `/api/seo/top-colleges/` (Pre-calculated stat delivery).

**Example Flow (Trending Request):**
1. Request: `GET /api/colleges/trending/?city=mumbai`
2. Django looks up Redis `ZREVRANGE rankings:trending:city:mumbai 0 9`.
3. Redis returns bytes `[104, 22, 5]`.
4. Django executes `SELECT * FROM colleges WHERE id IN (104, 22, 5)`.
5. Django serializes to JSON and returns HTTP 200.

---

## 11. Monitoring & Observability

*   **Sentry SDK**: Bootstrapped in [pathup_backend/pathup_backend/settings.py](pathup_backend/pathup_backend/settings.py) capturing all 500s safely.
*   **Structured Logging**: Nginx-style Gunicorn logs push out JSON format natively for easy ingestion into Datadog/ELK.
*   **Health Checks**: `/api/health/` attempts rapid 3-second ping tests against MySQL (`SELECT 1`), Redis (`PING`), and Meilisearch, returning a comprehensive system status payload for load balancers.

---

## 12. Security & Protection

*   **Rate Limiting**: DRF throttling limits API discovery hammering.
*   **Anti-Spam Metrics**: The Redis IP-Guard ensures ranking integrity.
*   **Crawler Control**: `/api/robots/` defines strict indexing rules.
*   **Canonicalization**: Every SEO endpoint enforces a single source-of-truth URL string to prevent Google duplicate content penalties.

---

## 13. Data Flow Examples

**Scenario: User opens a College Page**
1. Next.js requests `/api/colleges/iit-bombay/`
2. Django queries MySQL for the full object and nested courses.
3. Django fires a sub-millisecond Redis `setex` (IP guard) and `HINCRBY` (View count).
4. Django serializes the model and returns JSON.

**Scenario: Ranking Update Flow (Background)**
1. Midnight arrives. Celery Beat triggers [calculate_trending](pathup_backend/colleges/tasks.py#L52-L172).
2. Worker pulls 7 days of Redis view hashes.
3. Worker pulls average ratings from MySQL.
4. Worker applies math formula.
5. Worker destroys the old Redis `ZSET` and writes the new sorted leaderboard.

---

## 14. Scalability Considerations

*   **Database Isolation**: By moving analytical math (ranking counts) and heavy indexing entirely into Redis/Celery, the MySQL database is purely reserved for pristine relational reads. The site will scale significantly higher on standard hardware.
*   **Horizontal Celery Scaling**: If search indexing gets backed up, simply launching more instance nodes running `celery -A pathup_backend worker` instantly scales processing power.
*   **Redis Saturation**: Redis is single-threaded but handles ~100k queries/sec. Since we chunk SEO lists and IP-guards expire, memory footprint remains extremely stable over time.

---

## 15. Deployment Architecture

Required Services for Production:
1. **Web Process**: `gunicorn pathup_backend.wsgi` (API layer).
2. **Celery Worker Process**: `celery -A pathup_backend worker --loglevel=info`.
3. **Celery Beat Process**: `celery -A pathup_backend beat --loglevel=info`.
4. **Data Instances**: Managed MySQL, Managed Redis, Managed Meilisearch.

---

## 16. Future Extensibility

*   **Growing Analytics**: The Redis hashing structure easily adapts to tracking `course_views` or `university_views` merely by altering the root keys prefix.
*   **Evolving Ranking**: Extra signals (like "Favorites" or "Enrollments") can be trivially added as multipliers to the Celery scoring formula without touching SQL schemas.
*   **New Entities**: As modules like "Dormitories" or "Scholarships" are added, we simply inject those serializers into the existing [precompute_seo_aggregates](pathup_backend/colleges/tasks.py#L177-L259) task to immediately surface them to Google bots.
