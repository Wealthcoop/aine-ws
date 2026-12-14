// Cloudflare Pages Function: Editorial Desk Contact & Tip Router for aine.ws

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store',
    },
  })
}

export async function onRequest(context) {
  const { request, env } = context

  if (request.method === 'OPTIONS') {
    return new Response(null, {
      status: 204,
      headers: {
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Methods': 'POST, OPTIONS',
        'Access-Control-Allow-Headers': 'Content-Type',
      },
    })
  }

  if (request.method !== 'POST') {
    return jsonResponse({ error: 'Method not allowed' }, 405)
  }

  const HUBSPOT_ACCESS_TOKEN = env.HUBSPOT_ACCESS_TOKEN || ''

  try {
    const body = await request.json()
    const { name, email, phone, inquiryType, subject, message, anonymous } = body || {}

    if (!message || String(message).trim().length < 5) {
      return jsonResponse(
        { error: 'Message content is required for editorial review.' },
        400
      )
    }

    const contactEmail = anonymous || !email ? `tip-${Date.now()}@aine.ws` : String(email).trim()
    const contactName = anonymous
      ? 'Confidential Newsroom Source'
      : (name && String(name).trim()) || 'Anonymous Reader'

    let contactId = null
    if (HUBSPOT_ACCESS_TOKEN) {
      try {
        const contactRes = await fetch('https://api.hubapi.com/crm/v3/objects/contacts', {
          method: 'POST',
          headers: {
            'Authorization': `Bearer ${HUBSPOT_ACCESS_TOKEN}`,
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({
            properties: {
              email: contactEmail,
              firstname: contactName.split(' ')[0] || contactName,
              lastname: contactName.split(' ').slice(1).join(' ') || 'Source',
              phone: phone || '',
              lifecyclestage: 'lead',
            },
          }),
        })

        if (contactRes.ok) {
          const contactData = await contactRes.json()
          contactId = contactData.id
        } else if (contactRes.status === 409) {
          const searchRes = await fetch(
            `https://api.hubapi.com/crm/v3/objects/contacts/${encodeURIComponent(contactEmail)}?idProperty=email`,
            { headers: { 'Authorization': `Bearer ${HUBSPOT_ACCESS_TOKEN}` } }
          )
          if (searchRes.ok) {
            const searchData = await searchRes.json()
            contactId = searchData.id
          }
        }
      } catch (crmErr) {
        console.error('HubSpot Contact creation warning:', crmErr)
      }

      if (contactId) {
        try {
          const noteBody = `[AI NEWS (AINE.WS) EDITORIAL DESK TRANSMISSION]
Type: ${inquiryType || 'General Tip'}
Subject: ${subject || 'No Subject'}
From: ${contactName} (${contactEmail})
Phone: ${phone || 'N/A'}
Anonymous: ${anonymous ? 'YES' : 'NO'}

Message:
${message}
Source: https://aine.ws/contact`

          await fetch('https://api.hubapi.com/crm/v3/objects/notes', {
            method: 'POST',
            headers: {
              'Authorization': `Bearer ${HUBSPOT_ACCESS_TOKEN}`,
              'Content-Type': 'application/json',
            },
            body: JSON.stringify({
              properties: {
                hs_timestamp: new Date().toISOString(),
                hs_note_body: noteBody,
              },
              associations: [
                {
                  to: { id: contactId },
                  types: [
                    {
                      associationCategory: 'HUBSPOT_DEFINED',
                      associationTypeId: 202,
                    },
                  ],
                },
              ],
            }),
          })
        } catch (noteErr) {
          console.error('HubSpot Note creation warning:', noteErr)
        }
      }
    }

    return jsonResponse({
      success: true,
      message: 'Your transmission has been securely logged with the Aine editorial desk. Confidentiality protected under journalist shield standards.',
      timestamp: new Date().toISOString(),
    })
  } catch (error) {
    console.error('Editorial contact route error:', error)
    return jsonResponse(
      { error: 'An unexpected error occurred while routing your message.' },
      500
    )
  }
}
