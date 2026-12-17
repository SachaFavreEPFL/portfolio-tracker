import React, { useEffect, useRef, useState } from 'react';
import { api } from '../api/client';

interface GoogleSignInButtonProps {
  onCredential: (idToken: string) => void;
  disabled?: boolean;
}

export const GoogleSignInButton: React.FC<GoogleSignInButtonProps> = ({
  onCredential,
  disabled = false,
}) => {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const onCredentialRef = useRef(onCredential);
  const [gsiError, setGsiError] = useState<string | null>(null);
  const envClientId = import.meta.env.VITE_GOOGLE_CLIENT_ID?.trim() ?? '';
  const [clientId, setClientId] = useState<string>(envClientId);

  useEffect(() => {
    onCredentialRef.current = onCredential;
  }, [onCredential]);

  useEffect(() => {
    if (envClientId) {
      setClientId(envClientId);
      return;
    }

    let cancelled = false;
    api
      .getAuthConfig()
      .then((config) => {
        if (cancelled) return;
        const runtimeClientId = config.google_client_id?.trim() ?? '';
        if (runtimeClientId) {
          setClientId(runtimeClientId);
        } else {
          setGsiError(
            "GOOGLE_OAUTH_CLIENT_ID n'est pas configuré sur le serveur.",
          );
        }
      })
      .catch(() => {
        if (cancelled) return;
        setGsiError(
          "Impossible de récupérer la configuration Google Sign-In.",
        );
      });

    return () => {
      cancelled = true;
    };
  }, [envClientId]);

  useEffect(() => {
    if (!clientId) {
      return;
    }

    let cancelled = false;
    let attempts = 0;

    const tryInit = () => {
      if (cancelled) return;
      if (window.google?.accounts?.id && containerRef.current) {
        try {
          window.google.accounts.id.initialize({
            client_id: clientId,
            callback: (resp) => {
              if (resp.credential) {
                onCredentialRef.current(resp.credential);
              }
            },
          });
          containerRef.current.innerHTML = '';
          window.google.accounts.id.renderButton(containerRef.current, {
            theme: 'filled_black',
            size: 'large',
            text: 'signin_with',
            shape: 'pill',
            locale: 'fr',
          });
          setGsiError(null);
        } catch {
          setGsiError("Impossible d'initialiser Google Sign-In.");
        }
        return;
      }

      attempts += 1;
      if (attempts < 25) {
        window.setTimeout(tryInit, 200);
      } else {
        setGsiError('Script Google Identity Services indisponible.');
      }
    };

    tryInit();
    return () => {
      cancelled = true;
    };
  }, [clientId]);

  if (gsiError) {
    return (
      <div className="rounded-xl border border-amber-500/30 bg-amber-500/10 px-4 py-3 text-xs text-amber-300">
        {gsiError}
      </div>
    );
  }

  return (
    <div
      className={`flex justify-center ${disabled ? 'opacity-50 pointer-events-none' : ''}`}
      ref={containerRef}
    />
  );
};
