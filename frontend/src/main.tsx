import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { ClerkProvider } from "@clerk/clerk-react";
import App from "./App.tsx";
import "./index.css";

// clerk still backs the marketing/landing sign-in. the console uses the backend JWT instead,
// so we don't hard-fail when no key is set — fall back to a placeholder that mounts the
// provider in a signed-out state and keeps the app (and the JWT console) running.
const PLACEHOLDER_KEY = "pk_test_Y2xlcmsuZXhhbXBsZS5jb20k";
const PUBLISHABLE_KEY = import.meta.env.VITE_CLERK_PUBLISHABLE_KEY ?? PLACEHOLDER_KEY;

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <ClerkProvider publishableKey={PUBLISHABLE_KEY} afterSignOutUrl="/">
      <App />
    </ClerkProvider>
  </StrictMode>
);
