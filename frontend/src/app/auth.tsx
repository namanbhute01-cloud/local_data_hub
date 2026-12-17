import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import { api, setCsrfToken, setUnauthorizedHandler } from '../api/client';
import type { User } from '../types/api';

interface AuthValue {
  status: 'loading' | 'authenticated' | 'anonymous';
  user: User | null;
  expiresAt: string | null;
  login: (username: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  refreshMe: () => Promise<void>;
}

const AuthContext = createContext<AuthValue | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [status, setStatus] = useState<AuthValue['status']>('loading');
  const [user, setUser] = useState<User | null>(null);
  const [expiresAt, setExpiresAt] = useState<string | null>(null);

  const clearAuth = useCallback(() => {
    setCsrfToken(null);
    setUser(null);
    setExpiresAt(null);
    setStatus('anonymous');
  }, []);

  const refreshMe = useCallback(async () => {
    try {
      const me = await api.me();
      setCsrfToken(me.csrf_token);
      setUser(me.user);
      setExpiresAt(me.expires_at);
      setStatus('authenticated');
    } catch {
      clearAuth();
    }
  }, [clearAuth]);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      // Session expired or revoked: drop local auth state and return to login.
      clearAuth();
    });
    return () => setUnauthorizedHandler(null);
  }, [clearAuth]);

  useEffect(() => {
    void refreshMe();
  }, [refreshMe]);

  const login = useCallback(async (username: string, password: string) => {
    const response = await api.login(username, password);
    setCsrfToken(response.csrf_token);
    setUser(response.user);
    setExpiresAt(response.expires_at);
    setStatus('authenticated');
  }, []);

  const logout = useCallback(async () => {
    try {
      await api.logout();
    } catch {
      // Even if the session already expired, clear the browser-side state.
    } finally {
      clearAuth();
    }
  }, [clearAuth]);

  const value = useMemo<AuthValue>(
    () => ({ status, user, expiresAt, login, logout, refreshMe }),
    [status, user, expiresAt, login, logout, refreshMe],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthValue {
  const value = useContext(AuthContext);
  if (!value) throw new Error('useAuth must be used inside AuthProvider');
  return value;
}
