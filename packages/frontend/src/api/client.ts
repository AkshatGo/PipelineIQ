import axios from "axios";

export const api = axios.create({
  baseURL: import.meta.env.VITE_API_URL ?? "/api",
  headers: { "Content-Type": "application/json" },
  timeout: 10_000,
  withCredentials: true,
});

// Pages that work without a session; a 401 there is expected and must not redirect.
const PUBLIC_PATHS = ["/", "/login"];

api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (axios.isAxiosError(error) && error.response?.status === 401) {
      const isSessionProbe = error.config?.url?.endsWith("/auth/me");
      const onPublicPage = PUBLIC_PATHS.includes(window.location.pathname);
      if (!isSessionProbe && !onPublicPage) {
        window.location.assign("/login");
      }
    }
    return Promise.reject(error);
  },
);
