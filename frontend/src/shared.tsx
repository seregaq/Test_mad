import { useState, useEffect, useRef, type ReactNode } from "react";
import {
  AlertCircle,
  LoaderCircle,
  X,
  Clock3,
  CircleCheck,
  CircleX,
} from "lucide-react";
import { QueryClient, useMutation } from "@tanstack/react-query";

export const client = new QueryClient({
  defaultOptions: {
    queries: { retry: false, staleTime: 1000 },
    mutations: { retry: false },
  },
});
export class HttpError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}
export async function request<T = unknown>(
  url: string,
  body?: unknown,
): Promise<T> {
  let response: Response;
  try {
    response = await fetch(
      url,
      body === undefined
        ? { signal: AbortSignal.timeout(12000) }
        : {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
            signal: AbortSignal.timeout(15000),
          },
    );
  } catch {
    throw new HttpError(
      0,
      "Не удалось получить ответ. Проверьте соединение и историю операций.",
    );
  }
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    if (response.status === 401 && url.startsWith("/api/")) {
      client.setQueryData(["me"], null);
      client.removeQueries({ queryKey: ["dashboard"] });
      client.removeQueries({ queryKey: ["admin"] });
    }
    throw new HttpError(
      response.status,
      typeof data?.detail === "string"
        ? data.detail
        : response.status === 422
          ? "Проверьте введённые данные."
          : "Сервис временно недоступен. Повторите через несколько секунд.",
    );
  }
  return data;
}
export function useAction<T>(run: () => Promise<T>, done: (data: T) => void) {
  return useMutation({ mutationFn: run, onSuccess: done });
}
export const money = (v: number) =>
  (v < 0 ? "−" : "") +
  "$" +
  (Math.abs(v) / 100).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
export const stamp = (s: string) =>
  s
    ? new Date(s).toLocaleString("ru-RU", {
        day: "2-digit",
        month: "short",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      })
    : "—";
export const short = (s: string) => s?.slice(0, 8).toUpperCase() || "—";
export const cents = (s: string) =>
  /^\d{1,8}([.,]\d{0,2})?$/.test(s)
    ? Math.round(100 * Number(s.replace(",", ".")))
    : 0;
export function Notice({ error }: { error?: Error | null }) {
  return error ? (
    <div role="alert" className="notice">
      <AlertCircle size={17} />
      {error.message}
    </div>
  ) : null;
}
export function Spinner() {
  return <LoaderCircle className="animate-spin" size={18} />;
}
export function Loading() {
  return (
    <div className="flex items-center justify-center gap-3 p-10 text-slate-500">
      <Spinner /> Загружаем данные…
    </div>
  );
}
export function Empty({
  icon,
  title,
  sub,
}: {
  icon: ReactNode;
  title: string;
  sub: string;
}) {
  return (
    <div className="empty">
      <div>{icon}</div>
      <b>{title}</b>
      <p>{sub}</p>
    </div>
  );
}
export function Modal({
  title,
  children,
  close,
}: {
  title: string;
  children: ReactNode;
  close: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return (
    <dialog
      aria-label={title}
      ref={ref}
      onCancel={close}
      onClick={(e) => {
        if (e.target === ref.current) close();
      }}
    >
      <div className="modal-body">
        <div className="flex items-center justify-between gap-2 mb-5">
          <h2>{title}</h2>
          <button className="iconbtn" aria-label="Закрыть" onClick={close}>
            <X size={20} />
          </button>
        </div>
        {children}
      </div>
    </dialog>
  );
}
const names: Record<string, string> = {
  created: "Оформлен",
  pending: "В обработке",
  payment_pending: "В обработке",
  technical_failure: "Технический сбой",
  manual_review: "На проверке",
  credited: "Успешно",
  paid: "Оплачен",
  declined: "Отклонён",
  rejected: "Отклонён",
  cancelled: "Отклонён",
  refund_pending: "Возврат в пути",
  refunded: "Возвращён",
  review: "Проверяется",
  succeeded: "Успешно",
  running: "Сканирование",
  processing: "В обработке",
  completed: "Завершено",
  partial: "Частично",
  failed: "Ошибка",
  interrupted: "Прервано",
  ready: "Запланирована",
  sending: "Отправка",
  sent: "Доставлен",
  dropped: "Потерян",
  manual: "Вручную",
  recovered: "Восстановлено",
  aligned: "Синхронизировано",
  open: "Ожидание",
  error: "Ошибка",
  already_resolved: "Уже исправлено",
  already_processing: "Уже в работе",
  refund_started: "Начат возврат",
  applied: "Применено",
  duplicate: "Повтор",
  stale: "Устарело",
  retry: "Повтор",
};
export function Badge({
  status: s,
  label,
}: {
  status: string;
  label?: string;
}) {
  const ok = [
    "credited",
    "succeeded",
    "paid",
    "completed",
    "sent",
    "recovered",
    "applied",
    "aligned",
  ].includes(s);
  const bad = [
    "declined",
    "cancelled",
    "rejected",
    "technical_failure",
    "dropped",
    "failed",
    "error",
    "interrupted",
  ].includes(s);
  const Icon = ok ? CircleCheck : bad ? CircleX : Clock3;
  return (
    <span className={"badge " + (ok ? "good" : bad ? "bad" : "wait")}>
      <Icon size={14} />
      {label || names[s] || s || "Ожидание"}
    </span>
  );
}
export function MoneyInput({
  amount,
  set,
  min = 1,
}: {
  amount: string;
  set: (s: string) => void;
  min?: number;
}) {
  const [changed, touch] = useState(false);
  return (
    <>
      <label className="money-field">
        <span>$</span>
        <input
          aria-label="Сумма в долларах"
          required
          placeholder="0.00"
          inputMode="decimal"
          value={amount}
          onBlur={() => touch(true)}
          onChange={(e) => set(e.target.value.trim())}
          maxLength={11}
        />
        <span>USD</span>
      </label>
      {changed && cents(amount) < min && (
        <p className="text-red-700 text-xs mt-1">
          От {money(min)}, не более двух знаков после запятой.
        </p>
      )}
    </>
  );
}
export function Ribbon() {
  return (
    <svg className="ribbon" viewBox="0 0 510 360" aria-hidden="true">
      {Array.from({ length: 60 }, (_, i) => (
        <path
          key={i}
          d={`M${-80 + i * 4} 450 Q${420 - i * 5} ${190 - i * 6} 345 ${250 - i * 2} T${600 - i * 1.1} -140`}
          fill="none"
          stroke="#adf69a"
          strokeOpacity={0.14 + i / 150}
          strokeWidth="1.25"
        />
      ))}
    </svg>
  );
}
