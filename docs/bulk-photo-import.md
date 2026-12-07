# Bulk photo import and Add Arena menu

Admins use the header's **+** menu for creating arenas, downloading the arena Excel
template, importing arenas, and bulk uploading gallery photos. Hover opens the menu
on desktop; tapping toggles it on touch devices. Arrow keys navigate the actions,
Escape dismisses, and reduced-motion preferences remove the spring/stagger effects.
Owner screens retain their original Add Arena control.

## Uploading

For existing venues, choose **Bulk upload photos**, download the photo template,
copy exact references from its arena/turf reference sheets, and fill Images. Select
the workbook and ZIP and preview. A blank Turf Reference means the arena gallery.
For new venues, use the optional Images sheet in the arena workbook and choose
**Preview photos and import arenas** after the arena preview. Arenas are not created
until the uploader confirms the photo preview. Older arena templates without Images
remain supported. Old completed imports lacking saved turf-ID mappings use the
existing-venue photo template rather than guessing by turf name.

Images columns: Arena Reference, Turf Reference, Image Filename, Display Order.
Paths are exact, case-sensitive relative ZIP paths. Order is a positive integer,
unique within a gallery. New photos append; existing photos and covers are preserved.
The first successfully attached image becomes the cover of an empty gallery. If an
earlier failed image is retried later, the current cover remains first and the other
batch photos are sorted by Display Order.

Limits: 500 files, 200 MB ZIP, 500 MB expanded, 8 MB per image, 40 megapixels.
JPG/JPEG/PNG/WebP only; no encrypted/nested archives, unsafe paths, video, or payment QR.
The existing five-photo turf gallery cap is enforced at preview and again atomically
at attachment. Photos are extracted one at a time in the browser; only small previews
and the original ZIP remain in memory. At most three galleries upload concurrently,
with one in-flight photo per gallery.

Validation errors require an explicit **Fix first** or **Continue with valid items**
choice. Runtime failures stop scheduling new work (already in-flight photos may finish).
The uploader can retry failures or skip them and continue. Recent imports retain results;
reselect the same ZIP after refresh to resume. SHA-256 checks prevent changed files from
being silently substituted. Corrections contain only unfinished image rows and retain
their source arena-import reference where necessary.

## Backend and deployment

Install the updated Python dependencies and frontend lockfile. Apply migration
`202610290002_bulk_media_imports.sql` after `202610290001_admin_arena_imports.sql`,
then deploy backend before frontend. No production migration is run by local scripts.
The new migration is also required for existing single-photo uploads: both paths now
use the same atomic gallery append function to prevent lost updates.

The migration creates private `media_imports` / `media_import_items` tables, a private
`arena-import-staging` Storage bucket, restrictive staging access policies, and
service-role-only finalization/append functions. The existing `ARENA_MEDIA_BUCKET`
holds processed public images. Keep `SUPABASE_SERVICE_KEY` backend-only.

Under `/admin/media-imports`, active admins can download a template, create a multipart
preview (manifest JSON, optional workbook/source import ID), list their recent batches,
fetch a batch, authorize/finalize/skip/report failure for an item, and download a report
or correction workbook. All batch operations are restricted to the creating admin.
Signed upload requests contain a single server-assigned staging object path; no bucket
credentials are sent to the browser. The backend decodes and verifies actual content,
re-encodes it as WebP (maximum 2560px), generates 1280px/480px variants, then atomically
appends the gallery entry, stores a receipt, and writes the audit event.

Stable object paths and receipts make repeat finalization safe after lost responses.
Completed items return their receipt without uploading again. Original activation status
is unchanged: new arenas stay inactive, existing arenas retain their visibility.

Previews expire after 24 hours. Supabase signed upload tokens last two hours, so new
authorizations stop two hours before that deadline. Existing staged images can still
finalize until expiry. This follows Supabase's documented [signed-upload behavior](https://supabase.com/docs/reference/python/storage-from-createsigneduploadurl).

The protected `/cron/media-imports/cleanup` job runs daily using `CRON_SECRET`, removing
staging objects and unattached public variants from expired batches, with a two-hour
grace period for in-flight work. It processes up to 20 batches per invocation and retains
completed public images and database results. Deployment must enable the added Vercel
cron entry. If cleanup fails, the batch remains eligible for the next run.

## Verification

Run `poetry run pytest -q`, `poetry check`, frontend `npm run build`, `npm run lint`,
and the bundle budget script. Local verification additionally uses an isolated PostgreSQL
engine for migrations, receipts, ordering, concurrent append, expiry, and permissions;
browser checks use mocked APIs with real ZIP inspection and hashing. Before production,
smoke-test signed uploads and cleanup against a Supabase Preview project with the migrations
applied. No live Storage or database changes are made by the unit/browser tests.
