
import { useLocation, NavLink, Outlet } from 'react-router'
import { Button } from '@/components/ui/button'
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
        <header className="flex h-14 shrink-0 items-center gap-3 border-b px-4">
          <SidebarTrigger />

          <div className="h-4 w-px bg-border" />

          <span className="text-sm font-medium text-muted-foreground">
            Personal Trading Workspace
          </span>

          <div className="ml-auto flex shrink-0 items-center gap-2">
            <span className="hidden rounded-md border bg-muted px-2.5 py-1 text-xs font-medium tracking-wide text-muted-foreground sm:inline">
              LOCAL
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
