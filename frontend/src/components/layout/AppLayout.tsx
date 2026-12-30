
import { useLocation, NavLink, Outlet } from 'react-router'
import { Button } from '@/components/ui/button'
import { useTradingMode } from '@/hooks/use-trading-mode'
import {
  Activity,
  BookOpen,
  ChartLine,
  LayoutDashboard,
  ScanSearch,
  Settings,
} from 'lucide-react'

import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarInset,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarProvider,
  SidebarSeparator,
  SidebarTrigger,
} from '@/components/ui/sidebar'

const navigationItems = [
  { label: 'Dashboard', path: '/dashboard', icon: LayoutDashboard },
  { label: 'Market Scanner', path: '/scanner', icon: ScanSearch },
  { label: 'Trading Journal', path: '/journal', icon: BookOpen },
  { label: 'Reports', path: '/reports', icon: ChartLine },
  { label: 'Settings', path: '/settings', icon: Settings },
]

export default function AppLayout({
  onSignOut,
  signingOut,
}: {
  onSignOut: () => void
  signingOut: boolean
}) {
  const location = useLocation()
  const { mode, available, loading } = useTradingMode()

  return (
    <SidebarProvider defaultOpen>
      <Sidebar variant="inset" collapsible="icon">
        <SidebarHeader>
          <div className="flex items-center gap-3 px-2 py-2">
            <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-primary text-lg font-bold text-primary-foreground">
              B
            </div>

            <div className="grid flex-1 text-left text-sm leading-tight">
              <span className="truncate font-semibold">
                Binance Trading
              </span>
              <span className="truncate text-xs text-muted-foreground">
                Personal workspace
              </span>
            </div>
          </div>
        </SidebarHeader>

        <SidebarSeparator />

        <SidebarContent>
          <SidebarGroup>
            <SidebarGroupLabel>Workspace</SidebarGroupLabel>

            <SidebarMenu>
              {navigationItems.map((item) => {
                const Icon = item.icon
                const isActive = location.pathname === item.path

                return (
                  <SidebarMenuItem key={item.path}>
                    <SidebarMenuButton
                      render={<NavLink to={item.path} />}
                      isActive={isActive}
                      tooltip={item.label}
                    >
                      <Icon />
                      <span>{item.label}</span>
                    </SidebarMenuButton>
                  </SidebarMenuItem>
                )
              })}
            </SidebarMenu>
          </SidebarGroup>
        </SidebarContent>

        <SidebarSeparator />

        <SidebarFooter>
          <div className="flex items-center gap-2 px-2 py-2 text-xs text-muted-foreground">
            <Activity className="size-4 text-emerald-500" />
            <span>Local environment</span>
          </div>
        </SidebarFooter>
      </Sidebar>

      <SidebarInset>
        <header className="flex min-h-14 shrink-0 flex-wrap items-center gap-3 border-b px-4 py-2">
          <SidebarTrigger />

          <div className="hidden h-4 w-px bg-border md:block" />

          <span className="hidden text-sm font-medium text-muted-foreground md:inline">
            Personal Trading Workspace
          </span>

          <div className="ml-auto flex flex-wrap items-center justify-end gap-2">
            {mode?.environment === 'live' ? <span role="status" className="rounded-md border border-red-700 bg-red-700 px-2.5 py-1 text-xs font-bold tracking-wide text-white">LIVE</span> : null}
            {mode?.environment === 'live' && mode.exchange_target === 'testnet' ? (
              <span className="rounded-md border border-amber-400 px-2.5 py-1 text-xs font-semibold">
                TESTNET · VIRTUAL FUNDS
              </span>
            ) : null}
            <span data-testid="trading-mode-status" className={`rounded-md border px-2.5 py-1 text-xs font-medium tracking-wide ${mode?.environment === 'live' ? 'border-red-300 bg-red-50 text-red-900 dark:bg-red-950/40 dark:text-red-100' : 'bg-muted text-muted-foreground'}`}>
              {mode ? `${mode.environment === 'live' ? 'Live' : 'Paper'} · ${mode.operation_mode === 'manual' ? 'Manual' : 'Automated'}${available ? '' : ' (last known)'}` : loading ? 'Mode loading' : 'Mode unavailable'}
            </span>
            <Button variant="outline" size="sm" onClick={onSignOut} disabled={signingOut}>
              {signingOut ? 'Signing out…' : 'Sign out'}
            </Button>
          </div>
        </header>

        <main className="flex-1 p-6 md:p-8">
          <Outlet />
        </main>
      </SidebarInset>
    </SidebarProvider>
  )
}
