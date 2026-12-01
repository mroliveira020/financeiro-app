import React, { createContext, useContext, useEffect, useMemo, useRef, useState } from "react";
import api from "../services/http";
import { clearSession, getAccessToken, getStoredUser, storeSession } from "../services/auth";
import { safeErrorMessage } from "./authUtils";

const AuthContext = createContext(undefined);

const normalizeCapabilities = (user) => {
  if (!user) return [];
  const fromPayload = Array.isArray(user.capabilities) ? user.capabilities : [];
  const fromRole =
    user.role === "admin"
      ? ["admin", "prospector", "socio", "editor"]
      : user.role === "prospector"
        ? ["prospector", "editor"]
        : [];
  return Array.from(new Set([...fromPayload, ...fromRole].map((item) => `${item || ""}`.trim().toLowerCase()).filter(Boolean)));
};

export function AuthProvider({ children }) {
  const [token, setToken] = useState(() => getAccessToken());
  const [user, setUser] = useState(() => getStoredUser());
  const [loading, setLoading] = useState(!!token && !user);
  const [authError, setAuthError] = useState(null);
  const userRef = useRef(user);

  useEffect(() => {
    userRef.current = user;
  }, [user]);

  useEffect(() => {
    if (!token) {
      setUser(null);
      setLoading(false);
      return;
    }

    const controller = new AbortController();
    const shouldBlock = !userRef.current;
    let retryTimer;
    setLoading(shouldBlock);
    setAuthError(null);

    const validarSessao = async (tentativa = 0) => {
      try {
        const response = await api.get("/auth/me", { signal: controller.signal });
        if (controller.signal.aborted) return;
        setUser(response.data);
        storeSession(token, response.data);
        setAuthError(null);
      } catch (error) {
        if (controller.signal.aborted) return;
        const status = error?.response?.status;
        if (status === 401 || status === 403) {
          clearSession();
          setToken("");
          setUser(null);
          setAuthError("Sessão expirada. Faça login novamente.");
        } else if (tentativa === 0) {
          retryTimer = window.setTimeout(() => validarSessao(1), 1200);
          return;
        } else {
          setAuthError("Não foi possível verificar a sessão agora. Tente novamente em instantes.");
        }
      }
      if (shouldBlock && !controller.signal.aborted) setLoading(false);
    };

    validarSessao();
    return () => {
      controller.abort();
      window.clearTimeout(retryTimer);
    };
  }, [token]);

  useEffect(() => {
    const handleSessionChange = () => {
      setToken(getAccessToken());
      setUser(getStoredUser());
    };

    const handleSessionExpired = () => {
      clearSession();
      setToken("");
      setUser(null);
      setAuthError("Sessão expirada. Faça login novamente.");
    };

    window.addEventListener("auth-session-changed", handleSessionChange);
    window.addEventListener("auth-session-expired", handleSessionExpired);

    return () => {
      window.removeEventListener("auth-session-changed", handleSessionChange);
      window.removeEventListener("auth-session-expired", handleSessionExpired);
    };
  }, []);

  const login = async (email, password) => {
    setAuthError(null);
    try {
      const { data } = await api.post("/auth/login", { email, password });
      storeSession(data.token, data.user);
      setToken(data.token);
      setUser(data.user);
      return data.user;
    } catch (error) {
      const message = safeErrorMessage(error);
      setAuthError(message);
      throw new Error(message);
    }
  };

  const logout = async () => {
    try {
      await api.post("/auth/logout");
    } catch (error) {
      console.warn("[auth] Falha ao chamar logout:", error);
    } finally {
      clearSession();
      setToken("");
      setUser(null);
    }
  };

  const value = useMemo(
    () => ({
      user,
      token,
      isAuthenticated: !!user && !!token,
      isLoading: loading,
      error: authError,
      login,
      logout,
      clearError: () => setAuthError(null),
      hasRole: (...roles) => {
        if (!user) return false;
        const normalized = roles.length ? roles : ["prospector"];
        return normalized.map((item) => `${item || ""}`.trim().toLowerCase()).includes(`${user.role || ""}`.trim().toLowerCase());
      },
      hasCapability: (...capabilities) => {
        if (!user) return false;
        const normalized = capabilities.map((item) => `${item || ""}`.trim().toLowerCase()).filter(Boolean);
        if (!normalized.length) return false;
        const userCapabilities = normalizeCapabilities(user);
        return normalized.some((item) => userCapabilities.includes(item));
      },
    }),
    [user, token, loading, authError]
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

// eslint-disable-next-line react-refresh/only-export-components
export function useAuth() {
  const context = useContext(AuthContext);
  if (context === undefined) {
    throw new Error("useAuth deve ser utilizado dentro de AuthProvider");
  }
  return context;
}
