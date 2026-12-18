import { createBrowserRouter, Navigate } from 'react-router'

import { AppShell } from '@/components/app/AppShell'
import { AccountPage } from '@/features/account/AccountPage'
import { ArchivePage } from '@/features/archive/ArchivePage'
import { LoginPage } from '@/features/auth/LoginPage'
import { BetaPage } from '@/features/beta/BetaPage'
import { NotFound } from '@/features/errors/NotFound'
import { ProjectPage } from '@/features/projects/ProjectPage'
import { ProjectsPage } from '@/features/projects/ProjectsPage'
import { StudioPage } from '@/features/studio/StudioPage'

export const router = createBrowserRouter([
  { path: '/login', element: <LoginPage /> },
  {
    element: <AppShell />,
    children: [
      { index: true, element: <ProjectsPage /> },
      {
        path: 'p/:projectId',
        element: <ProjectPage />,
        children: [
          { index: true, element: <StudioPage /> },
          { path: 'clips', element: <ArchivePage /> },
        ],
      },
      { path: 'archive', element: <Navigate to="/" replace /> },
      { path: 'account', element: <AccountPage /> },
      { path: 'beta', element: <BetaPage /> },
      // Only admins ever load this chunk.
      { path: 'admin', lazy: async () => ({ Component: (await import('@/features/admin/AdminPage')).AdminPage }) },
      // Developers only; the server refuses the page to anyone else.
      { path: 'lab', lazy: async () => ({ Component: (await import('@/features/lab/LabPage')).LabPage }) },
      { path: '*', element: <NotFound /> },
    ],
  },
])
