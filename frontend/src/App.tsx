
import { Navigate, Route, Routes } from 'react-router'
import AppLayout from './components/layout/AppLayout'
import PlaceholderPage from './pages/PlaceholderPage'

function App() {
  return (
    <Routes>
      <Route element={<AppLayout />}>
        <Route index element={<Navigate to="/dashboard" replace />} />

        <Route
          path="dashboard"
          element={
            <PlaceholderPage
              title="Dashboard"
              description="Your trading workspace at a glance."
            />
          }
        />

        <Route
          path="scanner"
          element={
            <PlaceholderPage
              title="Market Scanner"
              description="Explore market opportunities and instrument data."
            />
          }
        />

        <Route
          path="journal"
          element={
            <PlaceholderPage
              title="Trading Journal"
              description="Review trading activity and historical records."
            />
          }
        />

        <Route
          path="reports"
          element={
            <PlaceholderPage
              title="Reports"
              description="Review performance reports and summaries."
            />
          }
        />

        <Route
          path="settings"
          element={
            <PlaceholderPage
              title="Settings"
              description="Manage application preferences and configuration."
            />
          }
        />

        <Route path="*" element={<Navigate to="/dashboard" replace />} />
      </Route>
    </Routes>
  )
}

export default App
