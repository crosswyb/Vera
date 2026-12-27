import { useCallback, useDeferredValue, useLayoutEffect, useState } from 'react'
import type { RouteKind } from '../lib/types'

function emptyQueries(authGeneration: number) {
  return { authGeneration, meetings: '', materials: '', meeting: '', meetingId: '' }
}

export function useScopedSearch(route: RouteKind, activeMeetingId: string, authGeneration: number) {
  const field = route === 'meeting' || route === 'materials' ? route : 'meetings'
  const meetingId = field === 'meeting' ? activeMeetingId : ''
  const [queries, setQueries] = useState(() => emptyQueries(authGeneration))
  const deferred = useDeferredValue(queries)

  // Keep both list filters when navigating. Discard a transcript query as soon
  // as its meeting closes, including navigation via history or a native event.
  useLayoutEffect(() => {
    setQueries(previous => {
      if (previous.authGeneration !== authGeneration) return emptyQueries(authGeneration)
      if (previous.meetingId && previous.meetingId !== meetingId) {
        return { ...previous, meeting: '', meetingId: '' }
      }
      return previous
    })
  }, [authGeneration, meetingId])

  const setSearchQuery = useCallback((value: string) => {
    setQueries(previous => previous.authGeneration === authGeneration
      ? { ...previous, meetingId, [field]: value }
      : previous)
  }, [field, meetingId, authGeneration])

  const clearMeetingQuery = useCallback(() => {
    setQueries(previous => previous.meetingId ? { ...previous, meeting: '', meetingId: '' } : previous)
  }, [])

  // Select the scope after deferring. A deferred string alone can otherwise
  // reach the first render of a different list, meeting or signed-in session.
  function queryFor(input: typeof queries) {
    if (input.authGeneration !== authGeneration) return ''
    if (field === 'meeting' && (input.meetingId !== meetingId || queries.meetingId !== meetingId)) return ''
    return input[field]
  }

  return { searchQuery: queryFor(queries), deferredSearchQuery: queryFor(deferred), setSearchQuery, clearMeetingQuery }
}
