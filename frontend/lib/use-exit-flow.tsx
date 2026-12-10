"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { useAuth } from "./auth-context";
import { useOrderInquiry } from "./order-inquiry-context";
import { ExitCancelDialog } from "./exit-cancel-dialog";

// Exit for the order-inquiry screens (order chat and return/refund). CSA-33: with a `pending` refund request it first
// asks whether to cancel it. Render `exitDialog` once in the page.
export function useExitFlow() {
  const { logout } = useAuth();
  const router = useRouter();
  const { refundRequest, leaveOrderThread, cancelPendingReturn } = useOrderInquiry();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const leave = async () => {
    await leaveOrderThread();
    logout();
    router.push("/");
  };

  const close = () => {
    setOpen(false);
    setError(null);
  };

  const exit = () => {
    if (refundRequest?.status === "pending") setOpen(true);
    else void leave();
  };

  const cancelAndExit = async () => {
    setBusy(true);
    setError(null);
    const result = await cancelPendingReturn();
    setBusy(false);
    if (result.error) {
      setError(result.error);
      return;
    }
    close();
    await leave();
  };

  const exitDialog = open ? (
    <ExitCancelDialog
      busy={busy}
      error={error}
      onYes={cancelAndExit}
      onNo={() => {
        close();
        void leave();
      }}
      onStay={close}
    />
  ) : null;

  return { exit, exitDialog };
}
