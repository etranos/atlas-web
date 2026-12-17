// EXAMPLE ONLY (placeholders). Copy the values into annotation-config.js.
//
// Everything in annotation-config.js is public by design: the project URL and the
// publishable key are meant to be visible in browsers. Security comes from Row Level
// Security and the RPC checks in annotation_backend/supabase/migrations.
// Never put the secret key, service_role key, database password or connection string here.
window.ATLAS_ANNOTATION_CONFIG = Object.freeze({
  // Production (hosted Supabase project):
  supabaseUrl: "https://YOUR-PROJECT-REF.supabase.co",
  supabasePublishableKey: "sb_publishable_REPLACE_ME",
  studyId: "atlas-pilot-v1",
  environment: "production",            // "production" | "local-supabase" | "local-demo"
  contactEmail: "study-team@example.org",
  // Must be listed under Auth > URL Configuration > Redirect URLs in Supabase.
  redirectUrl: "https://www.urbaneconomies.co.uk/annotation.html"

  // Local `supabase start` (development, fictional data only):
  //   supabaseUrl: "http://127.0.0.1:54321",
  //   supabasePublishableKey: "<publishable key printed by `supabase status`>",
  //   environment: "local-supabase",
  //   redirectUrl: "http://127.0.0.1:4321/annotation.html"
});
