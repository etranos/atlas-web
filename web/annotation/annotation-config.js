// Atlas annotation page configuration (PUBLIC: this file is published on GitHub Pages).
//
// Fill in ONLY public values once the research team has approved launch:
//   supabaseUrl             https://<project-ref>.supabase.co
//   supabasePublishableKey  the project's publishable key (sb_publishable_...) or legacy anon key.
//                           NEVER the secret / service_role key.
//   studyId                 the frozen study to annotate (e.g. "atlas-pilot-v1").
//   contactEmail            study team contact shown on the page.
// See annotation-config.example.js and annotation_backend/README.md.
//
// While these values are empty the page shows "not available" (it never falls back to a demo).
window.ATLAS_ANNOTATION_CONFIG = Object.freeze({
  supabaseUrl: "https://cjnwcjbugsjolcwaleqj.supabase.co",
  supabasePublishableKey: "sb_publishable_YJNx3sSRiv2dnmqF5MfI4Q_25f60gm5",
  studyId: "atlas-pilot-1",
  environment: "production",
  contactEmail: "leonardo.castrogonzalez@bristol.ac.uk or e.tranos@bristol.ac.uk",
  redirectUrl: "https://www.urbaneconomies.co.uk/annotation.html"
});
