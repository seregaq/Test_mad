import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  Plus,
  Wallet,
  ArrowUpRight,
  ArrowDownLeft,
  ArrowRight,
  Layers,
  ShoppingBag,
  ChevronRight,
  History,
  ReceiptText,
  RefreshCw,
} from "lucide-react";
import {
  client,
  request,
  useAction,
  money,
  cents,
  short,
  stamp,
  Badge,
  Modal,
  Notice,
  Spinner,
  Loading,
  MoneyInput,
  Empty,
  Ribbon,
} from "./shared";

export type Payment = {
  id: string;
  provider_payment_id?: string;
  amount_cents: number;
  credit_cents: number;
  fee_cents: number;
  status: string;
  created_at: string;
  credited_at: string;
  credit_source: string;
  cancel_reason: string;
  email?: string;
};
type Order = {
  id: string;
  description: string;
  status: string;
  amount_cents: number;
  created_at: string;
  attempted_at?: string;
  completed_at?: string;
  command_status?: string;
  sequence_no?: number;
  rejection_reason?: string;
};
type Entry = {
  entry_no: number;
  order_id?: string;
  payment_id?: string;
  delta_cents: number;
  balance_after_cents: number;
  posted_at: string;
};
type Data = {
  payments_blocked: boolean;
  wallet: { balance_cents: number };
  payments: Payment[];
  orders: Order[];
  ledger: Entry[];
};
const pending = (p: Payment) => ["created", "pending"].includes(p.status);
const tabs = ["Операции", "Пополнения", "Заказы"];
const labels = ["ledger", "payments", "orders"];
const refresh = () => client.invalidateQueries({ queryKey: ["dashboard"] });
function PaymentStatus({ p }: { p: Payment }) {
  return (
    <Badge
      status={p.status}
      label={
        ["refund_pending", "refunded"].includes(p.status)
          ? "Отклонён"
          : pending(p) || p.status === "review"
            ? "В обработке"
            : undefined
      }
    />
  );
}
function Details({ p }: { p: Payment }) {
  const cancel = useAction(
    () => request("/api/payments/" + p.id + "/cancel", {}),
    refresh,
  );
  return (
    <>
      <div className="between">
        <strong className="text-2xl">{money(p.amount_cents)}</strong>
        <PaymentStatus p={p} />
      </div>
      <div className="facts">
        <div>
          Платёж<b>#{short(p.id)}</b>
        </div>
        <div>
          Создан<b>{stamp(p.created_at)}</b>
        </div>
        <div>
          Комиссия<b>{money(p.fee_cents)}</b>
        </div>
        <div>
          К зачислению<b>{money(p.credit_cents)}</b>
        </div>
        {p.credited_at && (
          <div>
            Зачислено<b>{stamp(p.credited_at)}</b>
          </div>
        )}
      </div>
      <Notice error={cancel.error} />
      {pending(p) ? (
        <div className="grid gap-2">
          {p.provider_payment_id ? (
            <Link className="btn" to={"/operator/" + p.provider_payment_id}>
              Перейти к оплате <ArrowUpRight />
            </Link>
          ) : (
            <p className="flex gap-2">
              <Spinner />
              Ожидаем создания платежа у оператора…
            </p>
          )}
          <button
            className="btn light"
            disabled={cancel.isPending}
            onClick={() => cancel.mutate()}
          >
            Отменить пополнение
          </button>
        </div>
      ) : (
        <p>
          {p.status === "refund_pending"
            ? "Возврат на исходный способ оплаты в процессе."
            : p.status === "refunded"
              ? "Деньги возвращены на исходный способ оплаты."
              : p.status === "cancelled"
                ? p.cancel_reason === "customer"
                  ? "Пополнение отменено вами."
                  : "Платёж отклонён оператором."
                : p.status === "review"
                  ? "Оператор проверяет платёж."
                  : p.credit_source === "reconciliation"
                    ? "Восстановлено при сверке с оператором."
                    : "Пополнение подтверждено оператором."}
        </p>
      )}
    </>
  );
}
const orderResult: Record<string, string> = {
  rejected: "Недостаточно средств. Чтобы повторить покупку, оформите новый заказ.",
  paid: "Заказ оплачен с баланса кошелька.",
  technical_failure:
    "Из-за технического сбоя оплатить заказ не удалось. Средства не списаны. Для повторной покупки оформите новый заказ.",
  manual_review:
    "Администратор проверяет результат списания. Дождитесь решения, прежде чем повторять покупку.",
};
function OrderDetails({
  o,
  balance,
  topup,
}: {
  o: Order;
  balance: number;
  topup: (n: number) => void;
}) {
  const [request_id] = useState(() => crypto.randomUUID());
  const pay = useAction(
    () => request("/api/orders/" + o.id + "/pay", { request_id }),
    refresh,
  );
  return (
    <>
      <h3 className="text-xl break-words mb-2">{o.description}</h3>
      <div className="between">
        <strong className="text-2xl">{money(o.amount_cents)}</strong>
        <Badge status={o.status} />
      </div>
      <div className="facts">
        <div>
          Заказ<b>#{short(o.id)}</b>
        </div>
        <div>
          Оформлен<b>{stamp(o.created_at)}</b>
        </div>
        {o.sequence_no && (
          <div>
            Очередь оплаты<b>№ {o.sequence_no}</b>
          </div>
        )}
        {o.attempted_at && (
          <div>
            Запрос оплаты<b>{stamp(o.attempted_at)}</b>
          </div>
        )}
        {o.completed_at && (
          <div>
            Результат<b>{stamp(o.completed_at)}</b>
          </div>
        )}
        <div>
          На балансе<b>{money(balance)}</b>
        </div>
      </div>
      <Notice error={pay.error} />
      {o.status === "created" ? (
        balance >= o.amount_cents ? (
          <button
            className="btn w-full"
            disabled={pay.isPending || pay.isSuccess}
            onClick={() => pay.mutate()}
          >
            Оплатить {money(o.amount_cents)}{" "}
            {(pay.isPending || pay.isSuccess) && <Spinner />}
          </button>
        ) : (
          <>
            <p className="mb-3">
              Для оплаты не хватает {money(o.amount_cents - balance)}.
            </p>
            <button
              className="btn w-full"
              onClick={() => topup(o.amount_cents - balance)}
            >
              Пополнить кошелёк
            </button>
          </>
        )
      ) : (
        <p>
          {orderResult[o.status] ||
            "Запрос зарегистрирован. Ожидаем результат оплаты."}
        </p>
      )}
    </>
  );
}
function NewOrder({ done }: { done: (id: string) => void }) {
  const [amount, setAmount] = useState(""),
    [description, describe] = useState("");
  const [key, setKey] = useState(() => crypto.randomUUID());
  const create = useAction(
    () =>
      request<Order>("/api/orders", {
        description: description.trim(),
        amount_cents: cents(amount),
        request_id: key,
      }),
    (o) => {
      refresh();
      done(o.id);
    },
  );
  return (
    <form
      className="grid gap-4"
      onSubmit={(e) => {
        e.preventDefault();
        create.mutate();
      }}
    >
      <label>
        Название заказа
        <input
          maxLength={200}
          required
          placeholder="Например, рюкзак"
          value={description}
          onChange={(e) => {
            setKey(crypto.randomUUID());
            describe(e.target.value);
          }}
        />
      </label>
      <div>
        <b>Стоимость</b>
        <MoneyInput
          amount={amount}
          set={(s) => {
            setKey(crypto.randomUUID());
            setAmount(s);
          }}
        />
      </div>
      <Notice error={create.error} />
      <button
        className="btn"
        disabled={!description.trim() || !cents(amount) || create.isPending}
      >
        Оформить заказ {create.isPending ? <Spinner /> : <ArrowRight />}
      </button>
    </form>
  );
}
function ConcurrentOrders({ balance }: { balance: number }) {
  const [keys] = useState(() =>
    ["A", "B"].map((name) => ({
      description: "Проверка FIFO · " + name,
      request_id: crypto.randomUUID(),
      pay: crypto.randomUUID(),
    })),
  );
  const demo = useAction(async () => {
    const orders = await Promise.all(
      keys.map(({ description, request_id }) =>
        request<Order>("/api/orders", {
          description,
          request_id,
          amount_cents: 8000,
        }),
      ),
    );
    await Promise.all(
      orders.map((order, i) =>
        request("/api/orders/" + order.id + "/pay", {
          request_id: keys[i].pay,
        }),
      ),
    );
  }, refresh);
  if (balance !== 10000 && !demo.error) return null;
  return (
    <div className="bg-emerald-50 flex flex-wrap items-center justify-between gap-3 p-5 text-sm">
      <div>
        <b>Проверка FIFO</b>
        <p>
          Создать два заказа и отправить обе оплаты одновременно с этого счёта.
        </p>
      </div>
      <button
        className="btn compact"
        disabled={demo.isPending || demo.isSuccess}
        onClick={() => demo.mutate()}
      >
        {demo.isPending ? (
          <Spinner />
        ) : demo.isSuccess ? (
          "Запросы отправлены"
        ) : (
          "Оплатить два заказа по $80"
        )}
      </button>
      <Notice error={demo.error} />
    </div>
  );
}
export default function WalletPage({ fee }: { fee: number }) {
  const [search, params] = useSearchParams(),
    navigate = useNavigate();
  const [amount, set] = useState("100"),
    [key, setKey] = useState(() => crypto.randomUUID());
  const tab = Math.max(0, labels.indexOf(search.get("tab") || "")),
    detail = search.get("id");
  const top = useRef<HTMLFormElement>(null);
  const amountCents = cents(amount),
    feeCents = Math.round((amountCents * fee) / 10000);
  const change = (v: string) => {
    set(v);
    setKey(crypto.randomUUID());
  };
  const {
    data: d,
    error,
    isPending,
  } = useQuery({
    queryKey: ["dashboard"],
    queryFn: () => request<Data>("/api/dashboard"),
    refetchInterval: 2000,
  });
  const choose = (tab: number, id?: string) =>
    params({ tab: labels[tab], ...(id ? { id } : {}) });
  const payment = d?.payments.find((p) => p.id === detail),
    order = d?.orders.find((o) => o.id === detail);
  const create = useAction(
    () =>
      request<Payment>("/api/payments", {
        amount_cents: amountCents,
        request_id: key,
      }),
    (p) => {
      setKey(crypto.randomUUID());
      refresh();
      if (p.provider_payment_id) navigate("/operator/" + p.provider_payment_id);
      else params({ tab: "payments", id: p.id, auto: "1" });
    },
  );
  useEffect(() => {
    if (search.has("auto") && payment?.provider_payment_id && pending(payment))
      navigate("/operator/" + payment.provider_payment_id, { replace: true });
  }, [search, payment, navigate]);
  if (isPending) return <Loading />;
  if (!d) return <Notice error={error} />;
  const balance = d.wallet.balance_cents;
  const list = [d.ledger, d.payments, d.orders][tab];
  const close = () => choose(tab);
  return (
    <>
      <div className="page-title">
        <h1>Мой кошелёк</h1>
        <button className="btn" onClick={() => choose(2, "new")}>
          <Plus />
          Новый заказ
        </button>
      </div>
      <Notice error={error} />
      {d.payments_blocked && (
        <div className="notice" role="alert">
          Администратор проверяет одну из оплат. Следующие заказы будут ждать
          в очереди. Пополнение кошелька доступно.
        </div>
      )}
      <div className="summary">
        <div className="hero balance">
          <Ribbon />
          <div className="flex items-center gap-2 font-semibold">
            <Wallet size={21} /> Доступный баланс
          </div>
          <strong>{money(balance)}</strong>
          <div className="flex items-center gap-2">
            <span className="dot" />
            USD <span className="opacity-50">/</span> Внутренний счёт
          </div>
        </div>
        <form
          className="card topup"
          ref={top}
          onSubmit={(e) => {
            e.preventDefault();
            create.mutate();
          }}
        >
          <h2>Пополнить баланс</h2>
          <MoneyInput amount={amount} set={change} min={100} />
          <div className="presets">
            {[10, 50, 100, 200].map((n) => (
              <button
                type="button"
                className={amountCents === 100 * n ? "chosen" : ""}
                key={n}
                onClick={() => change("" + n)}
              >
                ${n}
              </button>
            ))}
          </div>
          <p>
            Комиссия {fee / 100}% · К зачислению{" "}
            <b>{money(amountCents - feeCents)}</b>
          </p>
          <Notice error={create.error} />
          <button
            disabled={
              amountCents < 100 || amountCents <= feeCents || create.isPending
            }
            className="btn w-full"
          >
            Пополнить {create.isPending ? <Spinner /> : <ArrowRight />}
          </button>
        </form>
      </div>
      <section className="card history">
        <div className="tabs">
          {tabs.map((name, i) => (
            <button
              className={i === tab ? "chosen" : ""}
              key={name}
              onClick={() => choose(i)}
            >
              {name}
            </button>
          ))}
          <RefreshCw
            className="ml-auto opacity-50"
            size={16}
            aria-label="Обновляется автоматически"
          />
        </div>
        {tab === 2 && <ConcurrentOrders balance={balance} />}
        {!list.length && (
          <Empty
            icon={[<History />, <Layers />, <ShoppingBag />][tab]}
            title={
              [
                "Движений средств пока нет",
                "Пополнений пока нет",
                "Заказов пока нет",
              ][tab]
            }
            sub={
              [
                "Здесь появятся зачисления и списания.",
                "Введите сумму выше, чтобы начать.",
                "Нажмите «Новый заказ», чтобы оформить покупку.",
              ][tab]
            }
          />
        )}
        {tab === 0 &&
          d.ledger.map((l) => (
            <button
              className="line"
              key={l.entry_no}
              onClick={() =>
                choose(l.order_id ? 2 : 1, l.order_id || l.payment_id)
              }
            >
              <span className={"pict " + (l.order_id ? "debit" : "")}>
                {l.order_id ? <ArrowUpRight /> : <ArrowDownLeft />}
              </span>
              <span className="growcell">
                <b>
                  {l.order_id ? "Оплата заказа" : "Пополнение"} #
                  {short(l.order_id || l.payment_id!)}
                </b>
                <small>{stamp(l.posted_at)}</small>
              </span>
              <span className="text-right">
                <b className={l.order_id ? "" : "credit"}>
                  {l.order_id ? "" : "+"}
                  {money(l.delta_cents)}
                </b>
                <small>Остаток {money(l.balance_after_cents)}</small>
              </span>
              <ChevronRight />
            </button>
          ))}
        {tab === 1 &&
          d.payments.map((p) => (
            <button className="line" key={p.id} onClick={() => choose(1, p.id)}>
              <span className="pict">
                <ArrowDownLeft />
              </span>
              <span className="growcell">
                <b>Пополнение #{short(p.id)}</b>
                <small>
                  {stamp(p.created_at)}{" "}
                  {p.credit_source === "reconciliation"
                    ? "· Восстановлено"
                    : ""}
                </small>
              </span>
              <PaymentStatus p={p} />
              <b>{money(p.amount_cents)}</b>
              <ChevronRight />
            </button>
          ))}
        {tab === 2 &&
          d.orders.map((o) => (
            <button className="line" key={o.id} onClick={() => choose(2, o.id)}>
              <span className="pict debit">
                <ReceiptText />
              </span>
              <span className="growcell">
                <b>{o.description}</b>
                <small>
                  #{short(o.id)} · {stamp(o.created_at)}
                  {o.sequence_no ? " · FIFO № " + o.sequence_no : ""}
                  {o.rejection_reason === "insufficient_funds"
                    ? " · Недостаточно средств"
                    : ""}
                </small>
              </span>
              <Badge
                status={o.status}
                label={o.status === "created" ? "К оплате" : undefined}
              />
              <b>{money(o.amount_cents)}</b>
              <ChevronRight />
            </button>
          ))}
      </section>
      {detail && (
        <Modal
          key={detail}
          title={
            detail === "new"
              ? "Новый заказ"
              : tab === 2
                ? "История заказа"
                : "Пополнение"
          }
          close={close}
        >
          {detail === "new" ? (
            <NewOrder done={(id) => choose(2, id)} />
          ) : payment ? (
            <Details p={payment} />
          ) : order ? (
            <OrderDetails
              o={order}
              balance={balance}
              topup={(n) => {
                close();
                change(
                  (
                    Math.max(
                      100,
                      Math.ceil((n * 10000) / Math.max(1, 10000 - fee)),
                    ) / 100
                  ).toFixed(2),
                );
                setTimeout(() => {
                  top.current?.scrollIntoView({ behavior: "smooth" });
                  top.current?.querySelector("input")?.focus();
                }, 50);
              }}
            />
          ) : error ? (
            <Notice error={error} />
          ) : (
            <Loading />
          )}
        </Modal>
      )}
    </>
  );
}
