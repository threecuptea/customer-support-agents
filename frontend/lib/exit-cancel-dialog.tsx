"use client";

import { Loader2, LogOut, XCircle } from "lucide-react";

// CSA-33: shown when the customer presses Exit while the order's refund request is still `pending`.
// "Yes" cancels the request, then exits; "No" exits and keeps it pending (it can be resumed after a re-login);
// "Stay" closes the dialog.
export function ExitCancelDialog({
  busy,
  error,
  onYes,
  onNo,
  onStay,
}: {
  busy: boolean;
  error: string | null;
  onYes: () => void;
  onNo: () => void;
  onStay: () => void;
}) {
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 px-4">
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="exit-cancel-title"
        className="bg-white rounded-xl shadow-soft max-w-md w-full p-5"
      >
        <h2 id="exit-cancel-title" className="text-lg font-semibold text-brand-navy mb-2">
          Cancel your pending return request before leaving?
        </h2>
        <p className="text-sm text-gray-600 mb-4">
          Your return request has not been processed yet. You can cancel it now, or keep it and resume it next time.
        </p>
        {error && (
          <p className="text-sm text-red-700 bg-red-50 border border-red-300 rounded-lg px-3 py-2 mb-4" role="alert">
            {error}
          </p>
        )}
        <div className="flex flex-wrap justify-end gap-3">
          <button
            onClick={onStay}
            disabled={busy}
            className="text-sm text-gray-500 hover:text-gray-800 disabled:opacity-50 px-2 py-2"
          >
            Stay
          </button>
          <button
            onClick={onNo}
            disabled={busy}
            className="inline-flex items-center gap-1.5 bg-white border border-gray-200 hover:bg-gray-50 disabled:opacity-50 text-gray-800 rounded-lg px-4 py-2 text-sm font-medium transition-colors"
          >
            <LogOut className="w-4 h-4" /> No, keep it and exit
          </button>
          <button
            onClick={onYes}
            disabled={busy}
            className="inline-flex items-center gap-1.5 bg-brand-purple hover:bg-brand-purple/90 disabled:opacity-50 text-white rounded-lg px-4 py-2 text-sm font-medium transition-colors"
          >
            {busy ? <Loader2 className="w-4 h-4 animate-spin" /> : <XCircle className="w-4 h-4" />} Yes, cancel it and exit
          </button>
        </div>
      </div>
    </div>
  );
}
