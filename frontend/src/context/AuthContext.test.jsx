import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AuthProvider, useAuth } from "./AuthContext";
import api from "../services/http";
import { clearSession, getAccessToken, getStoredUser } from "../services/auth";

vi.mock("../services/http", () => ({ default: { get: vi.fn() } }));
vi.mock("../services/auth", () => ({
  clearSession: vi.fn(),
  getAccessToken: vi.fn(),
  getStoredUser: vi.fn(),
  storeSession: vi.fn(),
}));

function Sessao() {
  const { isAuthenticated, isLoading } = useAuth();
  if (isLoading) return <p>Carregando sessão</p>;
  return <p>{isAuthenticated ? "Sessão ativa" : "Sessão encerrada"}</p>;
}

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe("Revalidação da sessão", () => {
  function montar(erro) {
    getAccessToken.mockReturnValue("sessao-de-teste");
    getStoredUser.mockReturnValue({ id: 2, role: "admin" });
    api.get.mockRejectedValue(erro);
    render(<AuthProvider><Sessao /></AuthProvider>);
  }

  it("abre a rota com o usuário salvo enquanto revalida a sessão", () => {
    getAccessToken.mockReturnValue("sessao-de-teste");
    getStoredUser.mockReturnValue({ id: 2, role: "admin" });
    api.get.mockReturnValue(new Promise(() => {}));
    render(<AuthProvider><Sessao /></AuthProvider>);
    expect(screen.getByText("Sessão ativa")).toBeVisible();
    expect(api.get).toHaveBeenCalledWith("/auth/me", expect.any(Object));
  });

  it("preserva o login e tenta revalidar em caso de falha transitória", async () => {
    montar(new Error("Network Error"));
    await waitFor(() => expect(api.get).toHaveBeenCalledTimes(2), { timeout: 2500 });
    expect(screen.getByText("Sessão ativa")).toBeVisible();
    expect(clearSession).not.toHaveBeenCalled();
  });

  it("encerra a sessão quando o servidor recusa o acesso", async () => {
    montar({ response: { status: 403 } });
    await screen.findByText("Sessão encerrada");
    expect(clearSession).toHaveBeenCalledOnce();
  });
});
