import { createRoot } from "react-dom/client";
import {
  BrowserRouter,
  Link,
  NavLink,
  Navigate,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { QueryClientProvider, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import {
  CreditCard,
  LogOut,
  ShieldCheck,
  Wallet,
  ArrowRight,
  LockKeyhole,
  Landmark,
} from "lucide-react";
import "@fontsource-variable/manrope";
import "./styles.css";
import {
  client,
  request,
  useAction,
  HttpError,
  Notice,
  Spinner,
  Loading,
  Ribbon,
} from "./shared";
import WalletPage from "./wallet";
import Admin from "./admin";
import Operator from "./operator";

type User = { id: string; email: string; role: string; fee_bps: number };
function Login() {
  const [signup, toggle] = useState(false),
    [email, setEmail] = useState(""),
    [password, setPassword] = useState("");
  const navigate = useNavigate();
  const auth = useAction(
    () =>
      request<User>("/api/auth/" + (signup ? "register" : "login"), {
        email,
        password,
      }),
    (user) => {
      client.removeQueries({ queryKey: ["dashboard"] });
      client.removeQueries({ queryKey: ["admin"] });
      client.setQueryData(["me"], user);
      navigate(user.role === "admin" ? "/admin" : "/", { replace: true });
    },
  );
  return (
    <section className="signin card">
      <div className="pitch hero">
        <Ribbon />
        <div className="flex items-center gap-2">
          <Landmark size={21} />
          <b>Кошелёк магазина</b>
        </div>
        <h1>
          Покупки
          <br />и платежи
          <br />
          <em>в одном месте</em>
        </h1>
        <p>
          Пополняйте баланс, оплачивайте заказы и следите за каждой операцией.
        </p>
      </div>
      <div className="signin-inner">
        <h2>{signup ? "Создать аккаунт" : "Вход в кабинет"}</h2>
        <form
          className="grid gap-4"
          onSubmit={(e) => {
            e.preventDefault();
            auth.mutate();
          }}
        >
          <label>
            Электронная почта
            <input
              type="email"
              autoComplete="email"
              placeholder="name@example.com"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              required
            />
          </label>
          <label>
            Пароль
            <input
              placeholder="От 8 символов"
              type="password"
              autoComplete={signup ? "new-password" : "current-password"}
              required
              minLength={8}
              maxLength={256}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </label>
          <Notice error={auth.error} />
          <button className="btn" disabled={auth.isPending}>
            {signup ? "Зарегистрироваться" : "Войти"}
            {auth.isPending ? <Spinner /> : <ArrowRight />}
          </button>
        </form>
        <button
          className="textbtn"
          onClick={() => {
            toggle(!signup);
            auth.reset();
          }}
        >
          {signup ? "Уже есть аккаунт? Войти" : "Создать аккаунт"}
        </button>
        {!signup && (
          <div className="demo">
            <small>Заполнить для демо</small>
            <div className="flex gap-2 flex-wrap">
              <button
                onClick={() => {
                  setEmail("demo@example.com");
                  setPassword("Demo123!");
                }}
              >
                Покупатель
              </button>
              <button
                onClick={() => {
                  setEmail("admin@example.com");
                  setPassword("Admin123!");
                }}
              >
                Администратор
              </button>
            </div>
          </div>
        )}
      </div>
    </section>
  );
}

function App() {
  const path = useLocation().pathname;
  const mock = path.startsWith("/operator");
  const navigate = useNavigate();
  const {
    data: user,
    isPending,
    error,
  } = useQuery({
    queryKey: ["me"],
    queryFn: async () => {
      try {
        return await request<User>("/api/auth/me");
      } catch (e) {
        if (e instanceof HttpError && e.status === 401) return null;
        throw e;
      }
    },
    enabled: !mock,
  });
  const logout = useAction(
    () => request("/api/auth/logout", {}),
    () => {
      client.clear();
      client.setQueryData(["me"], null);
      navigate("/");
    },
  );
  const admin = user?.role === "admin";
  return (
    <>
      <header>
        <div className="wrap">
          <Link to="/" className="brand">
            <img src="/mark.svg" alt="" width="36" height="36" />
            Форма
          </Link>
          <nav>
            {!admin && (
              <NavLink to="/">
                <Wallet />
                Кошелёк
              </NavLink>
            )}
            {(admin || (!user && !mock)) && (
              <NavLink to="/admin">
                <ShieldCheck />
                Сверка
              </NavLink>
            )}
            <NavLink to="/operator">
              <CreditCard />
              Оператор
            </NavLink>
          </nav>
          {user ? (
            <div className="flex gap-3 items-center ml-auto">
              <span className="email">{user.email}</span>
              <button
                className="iconbtn"
                title="Выйти"
                aria-label="Выйти"
                onClick={() => logout.mutate()}
              >
                <LogOut size={18} />
              </button>
            </div>
          ) : (
            mock && (
              <Link className="textbtn ml-auto" to="/">
                В магазин
              </Link>
            )
          )}
        </div>
      </header>
      <main className="wrap">
        <Notice error={logout.error} />
        {mock ? (
          <Routes>
            <Route path="/operator/:id?" element={<Operator />} />
            <Route path="*" element={<Navigate to="/operator" />} />
          </Routes>
        ) : isPending ? (
          <Loading />
        ) : error ? (
          <>
            <Notice error={error} />
            <button
              className="btn mt-4"
              onClick={() => client.invalidateQueries()}
            >
              Повторить
            </button>
          </>
        ) : !user ? (
          <Login />
        ) : admin ? (
          path === "/admin" ? (
            <Admin />
          ) : (
            <Navigate to="/admin" replace />
          )
        ) : path === "/" ? (
          <WalletPage fee={user.fee_bps} />
        ) : (
          <Navigate to="/" replace />
        )}
      </main>
      <footer className="wrap">
        <LockKeyhole size={15} /> Тестовая среда · Реальные деньги не
        списываются
      </footer>
    </>
  );
}
createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={client}>
    <BrowserRouter>
      <App />
    </BrowserRouter>
  </QueryClientProvider>,
);
