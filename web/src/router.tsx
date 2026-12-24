import { Text } from "@mantine/core";
import { Navigate, createBrowserRouter } from "react-router";
import { Layout } from "./Layout";
import { CompanyDetailPage } from "./pages/CompanyDetailPage";
import { ItemDetailPage } from "./pages/ItemDetailPage";
import { LibrariesPage } from "./pages/LibrariesPage";
import { LibraryWallPage } from "./pages/LibraryWallPage";
import { PlayPage } from "./pages/PlayPage";
import { SettingsPage } from "./pages/SettingsPage";
import { TasksPage } from "./pages/TasksPage";
import { UnmatchedPage } from "./pages/UnmatchedPage";

export const router = createBrowserRouter([
  { path: "/play/:itemId", element: <PlayPage /> },
  {
    path: "/",
    element: <Layout />,
    children: [
      { index: true, element: <Navigate to="/libraries" replace /> },
      { path: "libraries", element: <LibrariesPage /> },
      { path: "libraries/:libraryId", element: <LibraryWallPage /> },
      { path: "items/:itemId", element: <ItemDetailPage /> },
      { path: "companies/:companyId", element: <CompanyDetailPage /> },
      { path: "unmatched", element: <UnmatchedPage /> },
      { path: "tasks", element: <TasksPage /> },
      { path: "settings", element: <SettingsPage /> },
      { path: "*", element: <Text c="dimmed">没有这个页面。</Text> },
    ],
  },
]);
