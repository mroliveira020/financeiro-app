import { lazy, Suspense, useEffect } from "react";
import { Navigate, Routes, Route, useLocation } from "react-router-dom";
import { useCompactLayout } from "./hooks/useCompactLayout";
import AppLayout from "./components/layout/AppLayout";
import Login from "./pages/Login";
import RequireAuth from "./components/auth/RequireAuth";
import { AuthProvider } from "./context/AuthContext";
import Prospeccoes from "./pages/Prospeccoes";
import { useAuth } from "./context/AuthContext";

const Home = lazy(() => import("./pages/Home"));
const FinanceiroWorkspace = lazy(() => import("./pages/FinanceiroWorkspace"));
const Dashboard = lazy(() => import("./pages/Dashboard"));
const Usuarios = lazy(() => import("./pages/Usuarios"));
const PrimeiroAcesso = lazy(() => import("./pages/PrimeiroAcesso"));
const Tarefas = lazy(() => import("./pages/Tarefas"));

function RotaSobDemanda({ children }) {
  return (
    <Suspense fallback={<p className="p-3" role="status">Carregando página…</p>}>
      {children}
    </Suspense>
  );
}

const MOBILE_BREAKPOINT = 900;
const APP_TITLE_BASE = "Investimentos Imobiliários";

function getRouteTitle(pathname) {
  if (!pathname || pathname === "/") return `Carteira — ${APP_TITLE_BASE}`;
  if (pathname === "/financeiro") return `Carteira — ${APP_TITLE_BASE}`;
  if (pathname === "/prospeccoes") return `Prospecção — ${APP_TITLE_BASE}`;
  if (pathname === "/tarefas") return `Tarefas — ${APP_TITLE_BASE}`;
  if (pathname === "/usuarios") return `Usuários — ${APP_TITLE_BASE}`;
  if (pathname === "/login") return `Entrar — ${APP_TITLE_BASE}`;
  if (pathname === "/primeiro-acesso") return `Primeiro acesso — ${APP_TITLE_BASE}`;
  if (pathname.startsWith("/dashboard/")) return `Dashboard do Imóvel — ${APP_TITLE_BASE}`;
  return `Portal — ${APP_TITLE_BASE}`;
}

function isMobileDevice() {
  if (typeof window === "undefined") return false;
  const width = window.innerWidth <= MOBILE_BREAKPOINT;
  const coarsePointer = typeof window.matchMedia === "function"
    ? window.matchMedia("(pointer: coarse)").matches
    : false;
  const touchPoints = navigator.maxTouchPoints || 0;
  const userAgent = /Android|iPhone|iPad|iPod|IEMobile|Opera Mini/i.test(navigator.userAgent || "");
  return width && (coarsePointer || touchPoints > 0 || userAgent);
}

function FinanceiroEntry() {
  const { user, hasCapability } = useAuth();
  const location = useLocation();
  const compact = useCompactLayout();
  const canAccessFinance = Boolean(user?.finance_access || hasCapability("admin"));
  if (!canAccessFinance && hasCapability("prospector")) return <Navigate to="/prospeccoes" replace />;
  if (location.pathname === "/" && isMobileDevice()) return <Navigate to="/prospeccoes" replace />;
  if (compact) return location.pathname.startsWith("/dashboard/") ? <Dashboard /> : <Home />;
  return <FinanceiroWorkspace />;
}

function UsuariosEntry() {
  const { hasCapability } = useAuth();
  if (!hasCapability("admin")) {
    return <Navigate to="/" replace />;
  }
  return <Usuarios />;
}

function RouteDocumentMetadata() {
  const location = useLocation();

  useEffect(() => {
    document.documentElement.lang = "pt-BR";
    document.title = getRouteTitle(location.pathname);
  }, [location.pathname]);

  return null;
}

function App() {
  return (
    <AuthProvider>
      <RouteDocumentMetadata />
      <Routes>
        <Route path="/login" element={<Login />} />
        <Route path="/primeiro-acesso" element={<RotaSobDemanda><PrimeiroAcesso /></RotaSobDemanda>} />
        <Route element={<RequireAuth />}>
          <Route element={<AppLayout />}>
            <Route element={<RotaSobDemanda><FinanceiroEntry /></RotaSobDemanda>}>
              <Route path="/" element={<></>} />
              <Route path="/financeiro" element={<></>} />
              <Route path="/dashboard/:id" element={<></>} />
            </Route>
            <Route path="/prospeccoes" element={<Prospeccoes />} />
            <Route path="/tarefas" element={<RotaSobDemanda><Tarefas /></RotaSobDemanda>} />
            <Route path="/usuarios" element={<RotaSobDemanda><UsuariosEntry /></RotaSobDemanda>} />
          </Route>
        </Route>
      </Routes>
    </AuthProvider>
  );
}

export default App;
