import { QueryClientProvider, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import {
  Link,
  Navigate,
  NavLink,
  Outlet,
  Route,
  Routes,
  useNavigate,
  useOutletContext,
  useParams,
} from 'react-router'
import type { User } from './api/client.ts'
import { Heading } from './Heading.tsx'
import { CasePage } from './pages/CasePage.tsx'
import { Cases } from './pages/Cases.tsx'
import { SignIn } from './pages/SignIn.tsx'
import { followOtherTabs, signOut, useSession } from './session.ts'

export function App({ client }: { client: QueryClient }) {
  useEffect(() => followOtherTabs(client), [client])
  return (
    <QueryClientProvider client={client}>
      <Routes>
        <Route path="/sign-in" element={<SignedOut />} />
        <Route element={<SignedIn />}>
          <Route index element={<Navigate to="/cases" replace />} />
          <Route path="/cases" element={<CasesPage />} />
          <Route path="/cases/:id" element={<OneCase />} />
          <Route path="*" element={<NotFound />} />
        </Route>
      </Routes>
    </QueryClientProvider>
  )
}

function SignedOut() {
  const session = useSession()
  if (session.data?.state === 'in') return <Navigate to="/cases" replace />
  // Also without an answer: whoever signs in then reads what is wrong.
  return session.isPending ? <Loading /> : <SignIn why={session.data?.why} />
}

/** The frame of every page. Without a session, signing in happens at the same address. */
function SignedIn() {
  const session = useSession()
  if (session.isPending) return <Loading />
  if (session.isError) {
    return (
      <main>
        <Heading title="Serviqra cannot be reached" />
        <button type="button" onClick={() => void session.refetch()}>
          Try again
        </button>
      </main>
    )
  }
  if (session.data.state === 'out') return <SignIn why={session.data.why} />
  return (
    <>
      <a className="skip" href="#content">
        Skip to the content
      </a>
      <Header user={session.data.user} />
      <main id="content" tabIndex={-1}>
        <Outlet context={session.data.user} />
      </main>
    </>
  )
}

function CasesPage() {
  return <Cases user={useOutletContext<User>()} />
}

function OneCase() {
  const { id = '' } = useParams()
  // The key: another case is another page, with nothing left of this one.
  return <CasePage key={id} id={id} user={useOutletContext<User>()} />
}

function Header({ user }: { user: User }) {
  const client = useQueryClient()
  const navigate = useNavigate()
  const [hasFailed, setHasFailed] = useState(false)

  async function leave() {
    setHasFailed(false)
    try {
      await signOut(client)
      await navigate('/sign-in')
    } catch {
      setHasFailed(true)
    }
  }

  return (
    <header>
      <Link to="/cases" className="brand">
        Serviqra
      </Link>
      <nav aria-label="Main">
        <NavLink to="/cases">Cases</NavLink>
      </nav>
      <span className="person">{user.full_name}</span>
      <button type="button" onClick={() => void leave()}>
        Sign out
      </button>
      {hasFailed && (
        <p className="problem" role="alert">
          You are still signed in, because Serviqra cannot be reached. Try again.
        </p>
      )}
    </header>
  )
}

function Loading() {
  return (
    <main>
      <p role="status">Loading</p>
    </main>
  )
}

function NotFound() {
  return (
    <>
      <Heading title="This page does not exist" />
      <Link to="/cases">Go to the cases</Link>
    </>
  )
}
